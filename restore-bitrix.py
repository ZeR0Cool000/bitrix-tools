#!/usr/bin/env python3
"""Restore a trusted BitrixVM filesystem backup on a fresh Rocky 9 BitrixVM."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import secrets
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

SITE = Path("/home/bitrix/www")
WEB = "home/bitrix/www"
DATA = "var/lib/mysql"
SOCKET = "/tmp/recovery.sock"



def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def output(args, **kwargs):
    return run(args, stdout=subprocess.PIPE, **kwargs).stdout.decode().strip()


def sql(query):
    return output(["mysql", "--batch", "--skip-column-names"], input=query.encode())


def select_member(member):
    path = PurePosixPath(member.name)
    require(not path.is_absolute() and ".." not in path.parts,
            "Небезопасный путь в архиве: " + member.name)
    for prefix, group in ((WEB, "www"), (DATA, "data")):
        try:
            rel = path.relative_to(prefix)
        except ValueError:
            continue
        if not rel.parts:
            return None
        if group == "www" and (rel.parts[:2] == ("bitrix", "backup")
                               or rel.parts == ("backup.tar",)):
            return None
        if group == "data" and rel.name in ("mysql.sock", "mysql.sock.lock"):
            return None
        return group, rel
    return None


def inspect_archive(archive):
    """Identify a source engine before selecting any executable or touching services."""
    sizes = {"www": 0, "data": 0}
    builds, redo, layouts, maria = set(), set(), set(), set()
    with tarfile.open(archive, "r:*") as tar:
        for member in tar:
            selected = select_member(member)
            if not member.isfile():
                continue
            if selected:
                sizes[selected[0]] += member.size
            name = str(PurePosixPath(member.name))
            if name in (DATA + "/aria_log_control", DATA + "/mariadb_upgrade_info"):
                maria.add(name)
            if name == DATA + "/mysql.ibd":
                layouts.add("8.0")
            if re.fullmatch(DATA + r"/[^/]+/b_module\.frm", name):
                layouts.add("5.7")
            is_redo = name == DATA + "/ib_logfile0" or re.fullmatch(
                DATA + r"/#innodb_redo/#ib_redo\d+", name)
            if is_redo:
                creator = tar.extractfile(member).read(48)[16:48].split(b"\0")[0]
                if b"MariaDB" in creator:
                    maria.add("redo: " + creator.decode("ascii", "replace"))
                match = re.search(rb"(?:MySQL|Percona(?: Server| XtraDB)?) (\d+\.\d+\.\d+)(-\d+)?\b", creator)
                if match:
                    redo.add(match[1].decode())
                    if match[2] and b"Percona" in creator:
                        builds.add(("percona", (match[1] + match[2]).decode()))
            # Read only the tail of relevant text logs; never print their contents.
            if not re.fullmatch(r"var/log/(?:mysqld\.log|mysql/error\.log|yum\.log|dnf\.rpm\.log)(?:[-.]\d+)?|var/lib/mysql/[^/]+\.err", name):
                continue
            with tar.extractfile(member) as f:
                f.seek(max(0, member.size - 2**20))
                lines = f.read().decode("utf-8", "replace").splitlines()
            for line in reversed(lines):
                pkg = re.search(r"(?:Installed|Updated|Upgraded):\s+(?:\d+:)?"
                                r"(?:Percona-Server-server-(?:55|56|57)|percona-server-server)-"
                                r"(?:\d+:)?(\d+\.\d+\.\d+-\d+)\b", line, re.I)
                mysql_pkg = re.search(r"(?:Installed|Updated|Upgraded):\s+(?:\d+:)?mysql-community-server-"
                                      r"(?:\d+:)?(\d+\.\d+\.\d+)-", line, re.I)
                if re.search(r"(?:Installed|Updated|Upgraded):\s+(?:\d+:)?mariadb-server-\d", line, re.I):
                    maria.add(name)
                    break
                if mysql_pkg:
                    builds.add(("mysql", mysql_pkg[1]))
                    break
                startup = re.search(r"\bVersion:\s*['\x22]([^'\x22]+)['\x22]", line, re.I)
                if startup:
                    version = startup[1].removesuffix("-log")
                    if "MariaDB" in version:
                        maria.add("mysqld: " + version)
                        break
                    if "Percona Server" in line and re.fullmatch(r"\d+\.\d+\.\d+-\d+", version):
                        builds.add(("percona", version))
                        break
                    if "MySQL Community Server" in line and re.fullmatch(r"\d+\.\d+\.\d+", version):
                        builds.add(("mysql", version))
                        break
                if pkg:
                    builds.add(("percona", pkg[1]))
                    break

    print("Метаданные архива: версии сервера =", sorted(builds),
          "; версии redo =", sorted(redo), "; формат =", sorted(layouts), flush=True)
    require(not maria, "Обнаружены признаки MariaDB: " + ", ".join(sorted(maria)))
    require(all(sizes.values()), "В архиве нужны home/bitrix/www и var/lib/mysql")
    require(len(builds) == 1, "Точный дистрибутив и релиз не определены однозначно")
    family, version = builds.pop()
    series = ".".join(version.split(".")[:2])
    require(series in ("5.7", "8.0") and layouts == {series},
            "Формат физических файлов не соответствует поддерживаемым 5.7/8.0")
    require(not redo or redo == {version.split("-")[0]}, "Версии журнала и сервера расходятся")
    repository = "percona/percona-server" if family == "percona" else "library/mysql"
    image = repository + ":" + version
    print("Образ для восстановления:", image, flush=True)
    return sizes, image, version


def check_space(sizes, base):
    required = sizes["www"] + sizes["data"] * 3 + 1024**3
    require(shutil.disk_usage(base).free >= required,
            f"Для распаковки и импорта требуется ориентировочно {required / 1024**3:.1f} ГиБ")
    require(all(sizes.values()), "В архиве нужны home/bitrix/www и var/lib/mysql")


def unpack(archive, work):
    roots = {name: work / name for name in ("www", "data")}
    for root in roots.values():
        root.mkdir()
    # Defer all links until regular files are extracted. Never traverse archive links.
    links = []
    directories = {}
    with tarfile.open(archive, "r:*") as tar:
        for member in tar:
            selected = select_member(member)
            if not selected:
                continue
            group, rel = selected
            root = roots[group]
            dest = root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if member.isdir():
                dest.mkdir(exist_ok=True)
                directories[dest] = member.mode & 0o777
            elif member.isfile():
                with tar.extractfile(member) as src, dest.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                dest.chmod(0o600 | (member.mode & 0o155))
                os.utime(dest, (member.mtime, member.mtime))
            elif member.islnk() or member.issym():
                links.append((member, root, dest, group))
            else:
                raise RuntimeError("Особый тип файла в архиве: " + member.name)
    for member, root, dest, group in links:
        prefix = WEB if group == "www" else DATA
        target = member.linkname
        if member.islnk() or target.startswith("/"):
            rel = PurePosixPath(target.lstrip("/")).relative_to(prefix)
            target = os.path.relpath(root / rel, dest.parent)
        candidate = (dest.parent / target).resolve()
        require(root in (candidate, *candidate.parents), "Внешняя ссылка: " + member.name)
        if member.islnk():
            require(candidate.is_file(), "Цель жёсткой ссылки отсутствует: " + member.name)
            os.link(candidate, dest)
        else:
            dest.symlink_to(target)
    for dest, mode in directories.items():
        dest.chmod(0o700 | (mode & 0o055))
    for path in ("index.php", "bitrix/.settings.php", "bitrix/modules/main/include.php"):
        require((roots["www"] / path).is_file(), "В архиве отсутствует " + path)
    # Create only the empty backup directory for future Bitrix jobs.
    backup = roots["www"] / "bitrix/backup"
    backup.mkdir(exist_ok=True)
    require(not any(backup.iterdir()), "Каталог старых бэкапов должен быть пуст")
    require((roots["data"] / "ibdata1").is_file(), "В архиве отсутствует ibdata1")


def patch_legacy(site):
    def edit(relative, change):
        path = site / relative
        if path.is_file():
            before = path.read_bytes()
            after = change(before)
            if before != after:
                path.write_bytes(after)
                print("PHP 8: " + relative, flush=True)
                run(["php", "-d", "short_open_tag=1", "-l", str(path)])

    edit("bitrix/modules/main/tools.php", lambda s: re.sub(
        rb"(?m)^(\s*)\$GLOBALS \+= \$arr;[ \t]*$",
        rb"\1foreach ($arr as $key => $value) {\n\1    if (!array_key_exists($key, $GLOBALS)) $GLOBALS[$key] = $value;\n\1}", s))
    edit("bitrix/modules/main/include/urlrewrite.php", lambda s: re.sub(
        rb'(?m)^[ \t]*if \(ini_get_bool\("register_globals"\)\)\s*\$GLOBALS \+= \$vars;', b"", s))
    edit("bitrix/modules/bitrix.sitecorporate/include.php", lambda s: re.sub(
        rb"(?m)^([ \t]*)function ShowPanel\(\)", rb"\1public static function ShowPanel()", s)
         if b"$this" not in s and re.search(rb"class\s+CSiteCorporate\b", s, re.I) else s)


def site_php(site, code):
    return output(["sudo", "-u", "bitrix", "--", "php", "-d", "short_open_tag=1",
                   "-d", "display_errors=stderr", "-r", code, str(site)])


def quote(value):
    # Used only after setting NO_BACKSLASH_ESCAPES in the same MySQL session.
    return "'" + value.replace("'", "''") + "'"


def recover_database(data, db, work, name, repository_tag, version):
    dict_file = "b_module.frm" if version.startswith("5.7.") else "b_module.ibd"
    require((data / db / dict_file).is_file(), "В архиве не найдена таблица b_module базы " + db)
    if not shutil.which("podman"):
        run(["dnf", "-y", "install", "podman"])
    for registry in ("mirror.gcr.io", "docker.io"):
        image = registry + "/" + repository_tag
        if subprocess.run(["podman", "image", "exists", image]).returncode == 0:
            break
        if subprocess.run(["podman", "pull", image]).returncode == 0:
            break
    else:
        raise RuntimeError("Не удалось получить образ Percona")
    banner = output(["podman", "run", "--rm", "--network=none", "--entrypoint=mysqld", image, "--version"])
    vendor = "Percona Server" if repository_tag.startswith("percona/") else "MySQL Community Server"
    require(vendor in banner and re.search(r"\bVer\s+" + re.escape(version) + r"(?=\s|$)", banner),
            "Сборка загруженного образа отличается от архивной: " + banner)
    args = ["podman", "exec", name]
    client = ["--no-defaults", "--socket=" + SOCKET, "-uroot"]
    run(["podman", "run", "-d", "--name", name, "--network=none", "--user=mysql",
         "-v", str(data) + ":/var/lib/mysql:Z,U", "--entrypoint=mysqld", image,
         "--no-defaults", "--datadir=/var/lib/mysql", "--socket=" + SOCKET,
         "--pid-file=/tmp/recovery.pid", "--skip-networking", "--skip-grant-tables",
         "--skip-slave-start", "--event-scheduler=OFF"])
    try:
        for _ in range(120):
            if subprocess.run(args + ["mysqladmin", *client, "ping"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                break
            if output(["podman", "inspect", "-f", "{{.State.Running}}", name]) != "true":
                break
            time.sleep(2)
        else:
            raise RuntimeError("Истекло время запуска Percona")
        source = output(args + ["mysql", *client, "-NB", db, "-e", COUNTS])
        dump = work / "database.sql"
        with dump.open("xb") as f:
            run(args + ["mysqldump", *client, "--single-transaction", "--quick", "--hex-blob",
                        "--routines", "--events", "--triggers", "--no-tablespaces",
                        "--set-gtid-purged=OFF", "--default-character-set=utf8mb4", db], stdout=f)
        charset = output(args + ["mysql", *client, "-NB", db, "-e",
                                 "SELECT @@character_set_database, @@collation_database"]).split()
        require(len(charset) == 2 and all(re.fullmatch(r"[a-zA-Z0-9_]+", x) for x in charset),
                "Неизвестная кодировка исходной базы")
        return dump, source, charset
    finally:
        subprocess.run(["podman", "logs", "--tail", "30", name], stdout=sys.stderr)
        run(["podman", "rm", "-f", name])


COUNTS = ("SELECT (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()),"
          "(SELECT COUNT(*) FROM b_module)")


def ensure_empty(db):
    n = sql(f"SELECT (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{db}')"
            f"+(SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema='{db}')"
            f"+(SELECT COUNT(*) FROM information_schema.events WHERE event_schema='{db}');")
    require(n == "0", "Целевая база уже содержит объекты: " + db)


@contextlib.contextmanager
def pause():
    active = [s for s in ("crond", "httpd", "php-fpm", "nginx")
              if subprocess.run(["systemctl", "is-active", "--quiet", s]).returncode == 0]
    try:
        for service in active:
            run(["systemctl", "stop", service])
        yield
    finally:
        failures = [s for s in reversed(active) if subprocess.run(["systemctl", "start", s]).returncode]
        require(not failures, "Не запустились службы: " + ", ".join(failures))


def replace_db_login(stage, login, password):
    """Edit only unambiguous literal credentials; retain all other PHP bytes."""
    modern = stage / "bitrix/.settings.php"
    legacy = stage / "bitrix/php_interface/dbconn.php"
    literal = rb"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")"""
    updates = {}
    for path in (legacy, modern):
        if path == legacy and not path.exists():
            continue
        data = path.read_bytes()
        for field, value in (("login", login), ("password", password)):
            if path == modern:
                prefix = rb"""^[ \t]*['"]""" + field.encode() + rb"""['"]\s*=>\s*"""
                end = rb"(?=\s*[,\)])"
            else:
                var = b"DBLogin" if field == "login" else b"DBPassword"
                prefix = rb"^[ \t]*\$" + var + rb"\s*=\s*"
                end = rb"(?=\s*;)"
                if not re.search(rb"\$DB(?:Login|Password)\b", path.read_bytes()):
                    break
            pattern = re.compile(b"(" + prefix + b")" + literal + end, re.M)
            require(len(list(pattern.finditer(data))) == 1,
                    "Проверьте объявление " + field + " в " + str(path))
            data = pattern.sub(lambda m: m[1] + b"'" + value.encode("ascii") + b"'", data)
        updates[path] = data
    # Write as the application user, atomically, without printing either password.
    writer = """
import os, sys, tempfile
from pathlib import Path
p = Path(sys.argv[1])
fd, name = tempfile.mkstemp(dir=p.parent)
try:
    with os.fdopen(fd, 'wb') as f:
        f.write(sys.stdin.buffer.read())
    os.chmod(name, 0o640)
    os.replace(name, p)
finally:
    if os.path.exists(name): os.unlink(name)
"""
    for path, data in updates.items():
        run(["sudo", "-u", "bitrix", "--", "python3", "-c", writer, str(path)], input=data)


def restore(domain, prepared=None):
    require(os.geteuid() == 0, "Запустите от root")
    archive = SITE / "backup.tar"
    osinfo = Path("/etc/os-release").read_text()
    require(re.search(r'^ID="?rocky"?$', osinfo, re.M) and re.search(r'^VERSION_ID="?9(?:[."]|$)', osinfo, re.M),
            "Скрипт рассчитан на Rocky Linux 9 / BitrixVM 9")
    require(not SITE.is_symlink() and archive.is_file() and not archive.is_symlink(),
            "Ожидается /home/bitrix/www/backup.tar")
    archive.chmod(0o600)
    os.chown(archive, 0, 0)
    require(sql("SELECT VERSION()").startswith("8.0."), "Целевой сервер должен быть MySQL/Percona 8.0")
    for cmd in ("php", "sudo", "systemctl"):
        require(shutil.which(cmd), "Не найдена команда " + cmd)
    if (SITE / "bitrix/.settings.php").exists():
        existing_db = site_php(SITE, """
            $_SERVER['DOCUMENT_ROOT']=$argv[1]; chdir($argv[1]);
            $c=(require 'bitrix/.settings.php')['connections']['value']['default'];
            if (!in_array($c['host'], ['localhost','127.0.0.1'], true)) exit(1);
            echo $c['database'];
        """)
        require(re.fullmatch(r"[a-zA-Z0-9_]{1,64}", existing_db), "Неизвестная конфигурация текущего сайта")
        ensure_empty(existing_db)
    user = pwd.getpwnam("bitrix")
    sizes, image, version = inspect_archive(archive)
    if prepared:
        work = prepared
        require(work.parent == SITE.parent.parent and work.name.startswith("bitrix-restore-")
                and work.resolve() == work and work.stat().st_uid == 0
                and not work.stat().st_mode & 0o022, "Неверный каталог распаковки")
        private = work / "private"
        stage = work / "www"
        require(private.resolve() == private and private.stat().st_uid == 0
                and not private.stat().st_mode & 0o077 and (private / "data/ibdata1").is_file()
                and (stage / "bitrix/.settings.php").is_file() and not (private / "database.sql").exists()
                and not (private / "previous-www").exists(), "Ожидается распаковка до начала импорта")
    else:
        check_space(sizes, SITE)
        # Same filesystem as the document root. Old site is accessible only to root.
        work = Path(tempfile.mkdtemp(prefix="bitrix-restore-", dir=SITE.parent.parent))
        require(work.stat().st_dev == SITE.stat().st_dev, "Для переключения нужен один раздел с www")
        print("Каталог восстановления:", work, flush=True)
        work.chmod(0o711)
        private = work / "private"
        private.mkdir(mode=0o700)
        stage = work / "www"
        print("Распаковываю сайт и физическую базу (bitrix/backup пропускается)...", flush=True)
        unpack(archive, work)
        (work / "data").rename(private / "data")
        patch_legacy(stage)
        run(["chown", "-hR", f"{user.pw_uid}:{user.pw_gid}", str(stage)])
        # Preserve web-server access to static files on BitrixVM.
        run(["chmod", "-R", "u+rwX,g+rX", str(stage)])
        stage.chmod(stat.S_IMODE(SITE.stat().st_mode))
    config = json.loads(site_php(stage, """
        $_SERVER['DOCUMENT_ROOT']=$argv[1]; chdir($argv[1]);
        $config=require 'bitrix/.settings.php';
        $c=$config['connections']['value']['default'];
        echo json_encode([$c['database'],$c['login'],$c['password'],$c['host']]);
    """))
    db, login, password, host = config
    require(re.fullmatch(r"[a-zA-Z0-9_]{1,64}", db) and db.lower() not in
            ("mysql","sys","performance_schema","information_schema","ndbinfo"),
            "Недопустимое имя базы")
    require(host == "localhost", "Архивный хост БД должен быть localhost")
    ensure_empty(db)
    if login == "root":
        login = "bitrix" + str(secrets.randbits(64))
        password = "Bx7!" + secrets.token_hex(24)
        require(sql(f"SELECT COUNT(*) FROM mysql.user WHERE User='{login}'") == "0",
                "Имя новой учётной записи уже занято")
        replace_db_login(stage, login, password)
        verified = json.loads(site_php(stage, """
            $_SERVER['DOCUMENT_ROOT']=$argv[1]; chdir($argv[1]);
            $c=(require 'bitrix/.settings.php')['connections']['value']['default'];
            echo json_encode([$c['database'],$c['login'],$c['password'],$c['host']]);
        """))
        require(verified == [db, login, password, host], "Проверка новых настроек БД не прошла")
        print("Подготовлена отдельная учётная запись сайта:", login, flush=True)
    require(re.fullmatch(r"bitrix[0-9_]*", login) and password,
            "Проверьте имя пользователя сайта и наличие пароля")
    name = "bx-" + work.name
    dump, counts, charset = recover_database(private / "data", db, private, name, image, version)
    # The original physical archive and the verified logical dump remain available.
    print("Дамп готов. Переключаю сайт и импортирую базу...", flush=True)
    with pause():
        ensure_empty(db)
        sql(f"CREATE DATABASE IF NOT EXISTS `{db}` CHARACTER SET {charset[0]} COLLATE {charset[1]};"
            f"ALTER DATABASE `{db}` CHARACTER SET {charset[0]} COLLATE {charset[1]};")
        print("При ошибке импорта дамп и исходные файлы сохраняются в", private, flush=True)
        with dump.open("rb") as f:
            run(["mysql", "--binary-mode", "--local-infile=0", db], stdin=f)
        require(output(["mysql", "-NB", db, "-e", COUNTS]) == counts,
                "Количество объектов или модулей отличается")
        acct = f"'{login}'@'localhost'"
        exists = sql(f"SELECT COUNT(*) FROM mysql.user WHERE User='{login}' AND Host='localhost'")
        # Keep the previous VM password if it was different. Do not echo passwords in errors.
        auth = site_php(stage, """
            mysqli_report(MYSQLI_REPORT_OFF); $p=$argv[1]; $_SERVER['DOCUMENT_ROOT']=$p;
            chdir($p); $c=(require 'bitrix/.settings.php')['connections']['value']['default'];
            echo @mysqli_connect('localhost',$c['login'],$c['password']) ? 'ok' : 'no';
        """)
        if auth != "ok":
            if exists == "1":
                plugin = sql(f"SELECT plugin FROM mysql.user WHERE User='{login}' AND Host='localhost'")
                require(plugin in ("caching_sha2_password","mysql_native_password"), "Необычный плагин учётной записи")
                stmt = f"ALTER USER {acct} IDENTIFIED WITH {plugin} BY {quote(password)} RETAIN CURRENT PASSWORD"
            else:
                stmt = f"CREATE USER {acct} IDENTIFIED BY {quote(password)}"
            rc = subprocess.run(["mysql", "--batch", "--binary-mode"],
                                input=("SET SESSION sql_mode='NO_BACKSLASH_ESCAPES';\n"+stmt+";\n").encode(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
            require(rc == 0, "Не удалось настроить пароль сайта в MySQL")
        grant_db = db if sql("SELECT @@partial_revokes") == "1" else db.replace("_", r"\_")
        sql(f"GRANT ALL PRIVILEGES ON `{grant_db}`.* TO {acct}")
        activate(work, db)
    finish(work, domain)


def activate(work, db):
    stage = work / "www"
    previous = work / "private/previous-www"
    require(not previous.exists(), "Предыдущий каталог уже существует")
    # Verify staged application credentials independently of HTTP/session bootstrap.
    result = site_php(stage, """
        $_SERVER['DOCUMENT_ROOT']=$argv[1]; chdir($argv[1]);
        $c=(require 'bitrix/.settings.php')['connections']['value']['default'];
        $m=new mysqli($c['host'],$c['login'],$c['password'],$c['database']);
        $r=$m->query('SELECT DATABASE(), COUNT(*) FROM b_module')->fetch_row();
        echo json_encode($r);
    """)
    actual, modules = json.loads(result)
    require(actual == db and int(modules) > 0, "База из настроек сайта не прошла проверку")
    SITE.rename(previous)
    try:
        stage.rename(SITE)
    except BaseException:
        previous.rename(SITE)
        raise


def http_check(domain):
    # Follow only same-site HTTP(S) redirects, always through local nginx.
    from urllib.parse import urljoin, urlsplit
    url = "http://" + domain + "/"
    with tempfile.TemporaryDirectory() as tmp:
        body = Path(tmp) / "response"
        for _ in range(6):
            result = output(["curl", "-ksS", "--noproxy", "*", "--max-time", "45",
                             "--resolve", domain + ":80:127.0.0.1",
                             "--resolve", domain + ":443:127.0.0.1",
                             "-o", str(body), "-w", "%{http_code}\n%{redirect_url}", url])
            status, _, redirect = result.partition("\n")
            if status == "200":
                require(body.stat().st_size > 0, "Пустой HTTP 200")
                print("Главная страница:", url, "HTTP 200")
                return
            require(status in ("301", "302", "303", "307", "308") and redirect,
                    "Главная страница вернула HTTP " + status)
            url = urljoin(url, redirect)
            parts = urlsplit(url)
            require(parts.scheme in ("http", "https") and parts.hostname == domain
                    and parts.port in (None, 80, 443), "Редирект на другой адрес: " + url)
        raise RuntimeError("Слишком много перенаправлений")


def finish(work, domain):
    previous = work / "private/previous-www"
    if domain:
        try:
            http_check(domain)
        except BaseException:
            with pause():
                SITE.rename(work / "www")
                try:
                    previous.rename(SITE)
                except BaseException:
                    (work / "www").rename(SITE)
                    raise
            raise
    data = work / "private/data"
    if data.is_dir():
        shutil.rmtree(data)
    print(f"ГОТОВО. Сайт: {SITE}. Дамп: {work}/private/database.sql. Архив: {previous}/backup.tar")


def resume(work, domain):
    require(os.geteuid() == 0, "Запустите от root")
    require(work.parent == SITE.parent.parent and work.name.startswith("bitrix-restore-")
            and work.resolve() == work and work.stat().st_uid == 0
            and not work.stat().st_mode & 0o022, "Укажите каталог предыдущего восстановления")
    require((SITE / "backup.tar").is_file() and (work / "private/database.sql").is_file()
            and (work / "www/bitrix/.settings.php").is_file()
            and not (work / "private/previous-www").exists(), "Нет состояния для переключения")
    db = site_php(work / "www", """
        $_SERVER['DOCUMENT_ROOT']=$argv[1]; chdir($argv[1]);
        echo (require 'bitrix/.settings.php')['connections']['value']['default']['database'];
    """)
    require(re.fullmatch(r"[a-zA-Z0-9_]{1,64}", db), "Неизвестная база")
    with pause():
        activate(work, db)
    finish(work, domain)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect", action="store_true", help="Только определить версию СУБД в архиве")
    parser.add_argument("--domain", help="Домен для проверки главной страницы на этом сервере")
    parser.add_argument("--resume", type=Path, metavar="DIR", help="Переключить готовый сайт после успешного импорта")
    parser.add_argument("--from-unpacked", type=Path, metavar="DIR", help="Продолжить из каталога, распакованного до создания дампа")
    options = parser.parse_args()
    if options.from_unpacked and (options.resume or options.inspect):
        parser.error("--from-unpacked несовместим с --resume и --inspect")
    if options.resume and (not options.domain or options.inspect):
        parser.error("--resume требует --domain и несовместим с --inspect")
    if options.domain and not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", options.domain):
        parser.error("Введите домен без протокола и пути")
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        if options.inspect:
            inspect_archive(SITE / "backup.tar")
            sys.exit(0)
        lock = open("/run/bitrix-beget-restore.lock", "a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.umask(0o077)
        if options.resume:
            resume(options.resume, options.domain)
        else:
            restore(options.domain, options.from_unpacked)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, tarfile.TarError) as err:
        sys.exit("Остановка: " + str(err))
