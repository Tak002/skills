"""cdp.py — 원격 디버깅 포트(CDP)를 연 브라우저 창을 전용 프로필로 띄우고 관리한다.

사용법:
  python cdp.py launch [--port N] [--profile 이름 | --user-data-dir 경로] [--browser brave|chrome|edge|<경로>] [--url URL]
  python cdp.py list                      떠 있는 CDP 브라우저 (포트·브라우저·프로필·PID·탭 수)
  python cdp.py tabs  [--port N] [--all]  탭 목록 (--all 이면 iframe·worker 같은 다른 타겟도)
  python cdp.py open URL [--port N]       떠 있는 브라우저에 새 탭
  python cdp.py stop (--port N | --profile 이름 | --all) [--force]
  python cdp.py profiles                  저장된 프로필과 사용 중 여부

모든 명령에 --json. 종료 코드: 0 성공 · 1 오류 · 2 거부(포트·프로필 충돌, 브라우저 없음, 대상 없음).
의존성: Python 3.10+ 표준 라이브러리. 브라우저: Chromium 계열(Brave·Chrome·Edge).

원리: 브라우저를 --remote-debugging-port + 전용 --user-data-dir 로 띄운다. 포트는 브라우저 인스턴스(프로필) 단위라
붙으면 그 인스턴스의 모든 창·탭이 보인다. 프로필마다 인스턴스가 하나라서 여러 개를 띄우려면 프로필을 나눠야 한다
(같은 프로필로 다시 실행하면 새 프로세스가 기존 창에 합쳐지고 포트 인자는 무시된다).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOST = "127.0.0.1"
PORT_START = 9222
PORT_END = 9299
EXIT_OK, EXIT_ERR, EXIT_REFUSED = 0, 1, 2
IS_WIN = os.name == "nt"
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class Refused(Exception):
    """전제 조건이 맞지 않아 거부 (종료 코드 2)."""


# ---------------------------------------------------------------- 경로·브라우저


def home_dir() -> Path:
    env = os.environ.get("CDP_BROWSER_HOME")
    if env:
        return Path(env).expanduser()
    if IS_WIN:
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "cdp-browser"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "cdp-browser"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "cdp-browser"


def profiles_root() -> Path:
    return home_dir() / "profiles"


def browser_candidates(name: str) -> list[str]:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    win = {
        "brave": [rf"{local}\BraveSoftware\Brave-Browser\Application\brave.exe",
                  rf"{pf}\BraveSoftware\Brave-Browser\Application\brave.exe",
                  rf"{pf86}\BraveSoftware\Brave-Browser\Application\brave.exe"],
        "chrome": [rf"{pf}\Google\Chrome\Application\chrome.exe",
                   rf"{pf86}\Google\Chrome\Application\chrome.exe",
                   rf"{local}\Google\Chrome\Application\chrome.exe"],
        "edge": [rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
                 rf"{pf}\Microsoft\Edge\Application\msedge.exe",
                 rf"{local}\Microsoft\Edge\Application\msedge.exe"],
    }
    mac = {
        "brave": ["/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"],
        "chrome": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
        "edge": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
    }
    linux = {
        "brave": ["brave-browser", "brave"],
        "chrome": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
        "edge": ["microsoft-edge", "microsoft-edge-stable"],
    }
    if IS_WIN:
        return win.get(name, [])
    if sys.platform == "darwin":
        return mac.get(name, [])
    return [shutil.which(c) or "" for c in linux.get(name, [])]


def find_browser(spec: str | None) -> tuple[str, str]:
    """(종류, 실행 파일 경로). spec 이 없으면 CDP_BROWSER → brave → chrome → edge 순으로 찾는다."""
    spec = spec or os.environ.get("CDP_BROWSER") or "auto"
    if spec not in ("auto", "brave", "chrome", "edge"):
        path = Path(spec).expanduser()
        if not path.is_file():
            raise Refused(f"브라우저 실행 파일이 없다: {spec}")
        return path.stem.lower(), str(path)
    kinds = ["brave", "chrome", "edge"] if spec == "auto" else [spec]
    for kind in kinds:
        for cand in browser_candidates(kind):
            if cand and Path(cand).is_file():
                return kind, cand
    raise Refused(f"브라우저({'/'.join(kinds)})를 찾지 못했다. --browser <실행 파일 경로> 로 지정한다.")


# ---------------------------------------------------------------- HTTP·WebSocket


def http_json(port: int, path: str, method: str = "GET", timeout: float = 2.0):
    req = urllib.request.Request(f"http://{HOST}:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def cdp_version(port: int, timeout: float = 1.0) -> dict | None:
    try:
        v = http_json(port, "/json/version", timeout=timeout)
        return v if isinstance(v, dict) and "webSocketDebuggerUrl" in v else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def port_in_use(port: int) -> bool:
    # connect 가 아니라 bind 로 본다. Windows 는 닫힌 localhost 포트에 connect 하면 거부까지 수백 ms 가 걸린다.
    # 브라우저도 같은 127.0.0.1:<포트> 에 bind 하므로 여기서 bind 가 되면 브라우저도 된다.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HOST, port))
        except OSError:
            return True
    return False


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("연결이 닫혔다")
        buf += chunk
    return buf


def ws_call(ws_url: str, method: str, params: dict | None = None, timeout: float = 5.0) -> dict | None:
    """CDP 명령 하나를 보내고 같은 id 의 응답을 돌려준다. 응답 전에 연결이 닫히면 None (Browser.close 가 그렇다).
    Origin 헤더를 보내지 않으므로 --remote-allow-origins 없이 붙는다."""
    u = urllib.parse.urlparse(ws_url)
    sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket 핸드셰이크 중 연결이 닫혔다")
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" ":
            raise ConnectionError(f"WebSocket 핸드셰이크 실패: {status.decode(errors='replace')}")
        pending = head.split(b"\r\n\r\n", 1)[1]

        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            header = bytes([0x81, 0x80 | n])
        elif n < 65536:
            header = bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        else:
            header = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", n)
        sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        class _Reader:
            def __init__(self, first: bytes):
                self.buf = first

            def read(self, k: int) -> bytes:
                if len(self.buf) >= k:
                    out, self.buf = self.buf[:k], self.buf[k:]
                    return out
                out, self.buf = self.buf, b""
                return out + _recv_exact(sock, k - len(out))

        rd = _Reader(pending)
        message = b""
        while True:
            try:
                b1, b2 = rd.read(2)
            except (ConnectionError, OSError):
                return None
            opcode, length = b1 & 0x0F, b2 & 0x7F
            if length == 126:
                length = struct.unpack(">H", rd.read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", rd.read(8))[0]
            if b2 & 0x80:
                m = rd.read(4)
                data = bytes(b ^ m[i % 4] for i, b in enumerate(rd.read(length)))
            else:
                data = rd.read(length)
            if opcode == 0x8:
                return None
            if opcode in (0x9, 0xA):
                continue
            message += data
            if not b1 & 0x80:
                continue
            msg, message = json.loads(message.decode("utf-8")), b""
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})
    finally:
        sock.close()


# ---------------------------------------------------------------- 프로세스 찾기

PORT_ARG_RE = re.compile(r"--remote-debugging-port=(\d+)")
UDD_ARG_RE = re.compile(r'--user-data-dir=(?:"([^"]+)"|(\S+))')


def _process_rows() -> list[tuple[int, str, str]]:
    """(pid, 실행 파일, 명령줄) — 명령줄에 --remote-debugging-port 가 있는 프로세스."""
    rows: list[tuple[int, str, str]] = []
    if IS_WIN:
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "Get-CimInstance Win32_Process -Filter \"CommandLine like '%remote-debugging-port=%'\" | "
              "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=30).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return rows
        if not out:
            return rows
        try:
            data = json.loads(out)
        except ValueError:
            return rows
        for d in data if isinstance(data, list) else [data]:
            rows.append((int(d.get("ProcessId") or 0), d.get("ExecutablePath") or "", d.get("CommandLine") or ""))
    else:
        try:
            out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True,
                                 encoding="utf-8", errors="replace", timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            return rows
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if "--remote-debugging-port=" in cmd and pid.isdigit():
                rows.append((int(pid), cmd.split(" --", 1)[0].strip('"'), cmd))
    return rows


def _active_port(udd: str) -> int | None:
    """--remote-debugging-port=0 처럼 실제 포트가 명령줄과 다를 때 프로필의 DevToolsActivePort 를 읽는다."""
    try:
        first = (Path(udd) / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0]
        return int(first)
    except (OSError, ValueError, IndexError):
        return None


def profile_label(udd: str | None) -> str:
    if not udd:
        return "(알 수 없음)"
    try:
        p = Path(udd).resolve()
        root = profiles_root().resolve()
        if p.parent == root:
            return p.name
    except OSError:
        pass
    return udd


def discover() -> list[dict]:
    """떠 있는 CDP 브라우저. 프로세스 명령줄과 포트 응답을 합친다."""
    found: dict[int, dict] = {}
    for pid, exe, cmd in _process_rows():
        if "--type=" in cmd:  # 렌더러·GPU 등 자식 프로세스
            continue
        m = PORT_ARG_RE.search(cmd)
        if not m:
            continue
        um = UDD_ARG_RE.search(cmd)
        udd = (um.group(1) or um.group(2)) if um else None
        port = int(m.group(1))
        if port == 0 and udd:
            port = _active_port(udd) or 0
        if not port:
            continue
        found[port] = {"port": port, "pid": pid, "exe": exe, "user_data_dir": udd,
                       "profile": profile_label(udd), "managed": profile_label(udd) != udd}
    # 명령줄로 못 찾은 것(다른 사용자·권한으로 뜬 브라우저 등)은 기본 포트 범위를 훑어 보탠다
    candidates = [p for p in range(PORT_START, PORT_END + 1) if p not in found and port_in_use(p)]
    with ThreadPoolExecutor(max_workers=16) as pool:
        for port, v in zip(candidates, pool.map(lambda p: cdp_version(p, timeout=0.5), candidates)):
            if v:
                found[port] = {"port": port, "pid": None, "exe": None, "user_data_dir": None,
                               "profile": "(알 수 없음)", "managed": False}
    result = []
    for port in sorted(found):
        info = found[port]
        v = cdp_version(port)
        info["alive"] = v is not None
        info["browser"] = v.get("Browser") if v else None
        info["ws"] = v.get("webSocketDebuggerUrl") if v else None
        try:
            pages = [t for t in http_json(port, "/json/list") if t.get("type") == "page"] if v else []
        except (OSError, ValueError, urllib.error.URLError):
            pages = []
        info["tabs"] = len(pages)
        info["first_tab"] = (pages[0].get("title") or pages[0].get("url")) if pages else None
        result.append(info)
    return result


def find_instance(instances: list[dict], port: int | None = None, udd: str | None = None) -> dict | None:
    for i in instances:
        if port is not None and i["port"] == port:
            return i
        if udd and i.get("user_data_dir") and _same_path(i["user_data_dir"], udd):
            return i
    return None


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except OSError:
        return os.path.normcase(a) == os.path.normcase(b)


def profile_in_use_without_port(udd: str) -> bool:
    """디버깅 포트 없이 같은 프로필로 떠 있는 브라우저가 있는가 (있으면 새 실행이 거기 합쳐져 포트가 안 열린다)."""
    if not (Path(udd) / "SingletonLock").exists() and not (Path(udd) / "lockfile").exists():
        return False
    if IS_WIN:
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "Get-CimInstance Win32_Process -Filter \"CommandLine like '%user-data-dir=%'\" | "
              "Select-Object -ExpandProperty CommandLine")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                                 capture_output=True, encoding="utf-8", errors="replace", timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            return False
    else:
        out = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True,
                             encoding="utf-8", errors="replace").stdout
    for line in out.splitlines():
        um = UDD_ARG_RE.search(line)
        if um and "--type=" not in line and "--remote-debugging-port=" not in line \
                and _same_path(um.group(1) or um.group(2), udd):
            return True
    return False


# ---------------------------------------------------------------- 명령


def emit(args, data: dict, lines: list[str]) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print("\n".join(lines))


def attach_hint(port: int) -> list[str]:
    return [f'  붙기(Python Playwright): p.chromium.connect_over_cdp("http://{HOST}:{port}")',
            f"  탭 목록: http://{HOST}:{port}/json/list"]


def cmd_launch(args) -> int:
    instances = discover()

    if args.user_data_dir:
        udd = str(Path(args.user_data_dir).expanduser().resolve())
    elif args.profile:
        if not PROFILE_RE.match(args.profile):
            raise Refused(f"프로필 이름은 영문·숫자·.-_ 만 쓴다 (64자 이하): {args.profile!r}")
        udd = str(profiles_root() / args.profile)
    else:
        udd = None  # 포트를 정한 뒤 p<포트>

    # 같은 프로필이 이미 CDP 로 떠 있으면 그 인스턴스를 쓴다
    if udd:
        same = find_instance(instances, udd=udd)
        if same and same["alive"]:
            if args.port and args.port != same["port"]:
                raise Refused(f"프로필 '{profile_label(udd)}' 은 이미 {same['port']} 포트로 떠 있다. "
                              f"한 프로필은 인스턴스 하나뿐이라 {args.port} 로 또 띄울 수 없다.")
            opened = _open_tab(same["port"], args.url) if args.url else None
            data = {"status": "already-running", **_public(same), "opened": opened}
            emit(args, data, [f"이미 떠 있다: 포트 {same['port']} · 프로필 {same['profile']} · PID {same['pid']}"]
                 + ([f"새 탭: {args.url}"] if opened else []) + attach_hint(same["port"])
                 + [f"CDP: http://{HOST}:{same['port']}"])
            return EXIT_OK

    # 포트 정하기
    used = {i["port"] for i in instances}
    if args.port:
        port = args.port
        if port in used or port_in_use(port):
            owner = find_instance(instances, port=port)
            who = f"프로필 {owner['profile']} 이(가) 사용 중" if owner else "다른 프로그램이 사용 중"
            raise Refused(f"{port} 포트는 {who}이다. 다른 --port 를 주거나 비우고 실행한다.")
    else:
        port = next((p for p in range(PORT_START, PORT_END + 1) if p not in used and not port_in_use(p)), None)
        if port is None:
            raise Refused(f"{PORT_START}~{PORT_END} 에 빈 포트가 없다.")

    if udd is None:
        udd = str(profiles_root() / f"p{port}")
        same = find_instance(instances, udd=udd)
        if same and same["alive"]:
            raise Refused(f"기본 프로필 p{port} 가 이미 {same['port']} 포트로 떠 있다. --profile 을 지정한다.")

    if profile_in_use_without_port(udd):
        raise Refused(f"프로필 '{profile_label(udd)}' 이 디버깅 포트 없이 이미 열려 있다. 새로 띄우면 그 창에 합쳐져 포트가 "
                      "열리지 않는다. 그 창을 닫거나 다른 --profile 을 쓴다.")

    kind, exe = find_browser(args.browser)
    Path(udd).mkdir(parents=True, exist_ok=True)
    url = args.url or "about:blank"
    argv = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={udd}",
            "--no-first-run", "--no-default-browser-check", "--new-window", url]
    proc = _spawn_detached(argv)

    deadline = time.time() + args.timeout
    v = None
    while time.time() < deadline:
        v = cdp_version(port, timeout=0.5)
        if v:
            break
        if proc.poll() not in (None, 0):
            break
        time.sleep(0.3)
    if not v:
        raise RuntimeError(f"{args.timeout}초 안에 {port} 포트가 열리지 않았다 (브라우저 종료 코드 {proc.poll()}). "
                           "같은 프로필로 이미 떠 있는 창이 있는지, 보안 프로그램이 막는지 확인한다.")

    data = {"status": "launched", "port": port, "pid": proc.pid, "browser": v.get("Browser"), "kind": kind,
            "exe": exe, "profile": profile_label(udd), "user_data_dir": udd, "url": url,
            "ws": v.get("webSocketDebuggerUrl")}
    emit(args, data, [f"띄웠다: {kind} ({v.get('Browser')}) · 포트 {port} · 프로필 {profile_label(udd)} · PID {proc.pid}",
                      f"  프로필 폴더: {udd}"] + attach_hint(port) + [f"CDP: http://{HOST}:{port}"])
    return EXIT_OK


def _spawn_detached(argv: list[str]) -> subprocess.Popen:
    """이 스크립트·호출한 셸이 끝나도 브라우저가 살아 있게 떼어서 띄운다."""
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                "close_fds": True}
    if IS_WIN:
        base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        try:  # 호출한 셸의 Job 이 닫힐 때 같이 죽지 않게
            return subprocess.Popen(argv, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            return subprocess.Popen(argv, creationflags=base, **kw)
    return subprocess.Popen(argv, start_new_session=True, **kw)


def _public(i: dict) -> dict:
    return {k: i.get(k) for k in ("port", "pid", "browser", "profile", "user_data_dir", "tabs", "ws")}


def cmd_list(args) -> int:
    instances = discover()
    if args.json:
        print(json.dumps([_public(i) | {"alive": i["alive"], "first_tab": i["first_tab"], "managed": i["managed"]}
                          for i in instances], ensure_ascii=False, indent=2))
        return EXIT_OK
    if not instances:
        print("떠 있는 CDP 브라우저가 없다.")
        return EXIT_OK
    for i in instances:
        state = "" if i["alive"] else "  [포트 응답 없음]"
        print(f"{i['port']}  {i['browser'] or '?':<22} 프로필 {i['profile']}  PID {i['pid'] or '?'}  "
              f"탭 {i['tabs']}{state}")
        if i["first_tab"]:
            print(f"       └ {i['first_tab'][:100]}")
    return EXIT_OK


def _pick_port(args, instances: list[dict] | None = None) -> int:
    if getattr(args, "port", None):
        return args.port
    instances = instances if instances is not None else discover()
    alive = [i for i in instances if i["alive"]]
    if len(alive) == 1:
        return alive[0]["port"]
    if not alive:
        raise Refused("떠 있는 CDP 브라우저가 없다. 먼저 launch 한다.")
    raise Refused("CDP 브라우저가 여러 개다. --port 로 고른다: " + ", ".join(str(i["port"]) for i in alive))


def cmd_tabs(args) -> int:
    port = _pick_port(args)
    if not cdp_version(port):
        raise Refused(f"{port} 포트에 CDP 브라우저가 없다.")
    targets = http_json(port, "/json/list")
    if not args.all:
        targets = [t for t in targets if t.get("type") == "page"]
    if args.json:
        print(json.dumps([{k: t.get(k) for k in ("id", "type", "title", "url", "webSocketDebuggerUrl")}
                          for t in targets], ensure_ascii=False, indent=2))
        return EXIT_OK
    print(f"포트 {port}: {len(targets)}개")
    for t in targets:
        kind = f"[{t.get('type')}] " if args.all else ""
        print(f"  {t.get('id', '')[:8]}  {kind}{(t.get('title') or '')[:50]}")
        print(f"            {t.get('url', '')[:120]}")
    return EXIT_OK


def _open_tab(port: int, url: str) -> dict:
    # Chrome 111+ 는 /json/new 에 PUT 만 받는다. 쿼리 전체를 URL 로 해석하므로 통째로 인코딩한다.
    return http_json(port, "/json/new?" + urllib.parse.quote(url, safe=""), method="PUT", timeout=5)


def cmd_open(args) -> int:
    port = _pick_port(args)
    if not cdp_version(port):
        raise Refused(f"{port} 포트에 CDP 브라우저가 없다.")
    t = _open_tab(port, args.url)
    emit(args, {"port": port, "id": t.get("id"), "url": t.get("url")},
         [f"새 탭: 포트 {port} · {args.url}"])
    return EXIT_OK


def cmd_stop(args) -> int:
    instances = discover()
    if args.all:
        targets = [i for i in instances if i["alive"]]
    elif args.port:
        targets = [i for i in instances if i["port"] == args.port]
    elif args.profile:
        targets = [i for i in instances if i["profile"] == args.profile]
    else:
        raise Refused("--port, --profile, --all 중 하나를 준다.")
    if not targets:
        raise Refused("닫을 CDP 브라우저가 없다.")
    results = []
    for i in targets:
        how = "Browser.close"
        try:
            if i.get("ws"):
                ws_call(i["ws"], "Browser.close")
            else:
                raise ConnectionError("ws 없음")
        except (OSError, RuntimeError, ValueError):
            how = _kill(i.get("pid"), args.force)
        closed = _wait_closed(i["port"], 10)
        if not closed and how == "Browser.close" and i.get("pid"):
            how = _kill(i["pid"], args.force)
            closed = _wait_closed(i["port"], 5)
        results.append({"port": i["port"], "profile": i["profile"], "closed": closed, "how": how})
    emit(args, {"stopped": results},
         [f"{'닫았다' if r['closed'] else '안 닫혔다'}: 포트 {r['port']} · 프로필 {r['profile']} ({r['how']})"
          for r in results]
         + ([] if all(r["closed"] for r in results) else ["안 닫힌 것은 --force 로 강제 종료한다."]))
    return EXIT_OK if all(r["closed"] for r in results) else EXIT_ERR


def _kill(pid: int | None, force: bool) -> str:
    if not pid:
        return "PID 모름"
    if IS_WIN:
        # /T 는 /F 없이는 Chromium 자식 프로세스를 못 죽이고, /T 없는 닫기 요청은 Brave 가 무시하기도 한다.
        # 그래서 정상 종료는 Browser.close 에 맡기고 여기서는 --force 일 때만 트리째 강제 종료한다.
        if not force:
            subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
            return "taskkill"
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return "taskkill /T /F"
    import signal
    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except OSError:
        pass
    return "SIGKILL" if force else "SIGTERM"


def _wait_closed(port: int, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not cdp_version(port, timeout=0.3):
            return True
        time.sleep(0.3)
    return False


def cmd_profiles(args) -> int:
    root = profiles_root()
    instances = discover()
    rows = []
    if root.is_dir():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            inst = find_instance(instances, udd=str(d))
            rows.append({"profile": d.name, "path": str(d),
                         "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(d.stat().st_mtime)),
                         "port": inst["port"] if inst and inst["alive"] else None})
    if args.json:
        print(json.dumps({"root": str(root), "profiles": rows}, ensure_ascii=False, indent=2))
        return EXIT_OK
    print(f"프로필 폴더: {root}")
    if not rows:
        print("  (없음)")
    for r in rows:
        state = f"사용 중 (포트 {r['port']})" if r["port"] else "닫힘"
        print(f"  {r['profile']:<24} {r['modified']}  {state}")
    return EXIT_OK


# ---------------------------------------------------------------- 진입점


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="JSON 으로 출력")
    p = argparse.ArgumentParser(prog="cdp.py", description="CDP(원격 디버깅 포트) 브라우저를 전용 프로필로 띄우고 관리한다.")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("launch", parents=[common], help="CDP 브라우저를 새로 띄운다")
    s.add_argument("--port", type=int, help=f"디버깅 포트 (기본: {PORT_START}부터 빈 포트)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--profile", help="프로필 이름 (기본: p<포트>). 같은 이름이면 로그인이 유지된다")
    g.add_argument("--user-data-dir", help="프로필 폴더를 직접 지정")
    s.add_argument("--browser", help="brave | chrome | edge | <실행 파일 경로> (기본: CDP_BROWSER, 없으면 brave→chrome→edge)")
    s.add_argument("--url", help="처음 열 주소 (기본 about:blank)")
    s.add_argument("--timeout", type=float, default=20, help="포트가 열리길 기다리는 초 (기본 20)")
    s.set_defaults(func=cmd_launch)

    s = sub.add_parser("list", parents=[common], help="떠 있는 CDP 브라우저")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("tabs", parents=[common], help="탭 목록")
    s.add_argument("--port", type=int)
    s.add_argument("--all", action="store_true", help="page 가 아닌 타겟(iframe·worker 등)도")
    s.set_defaults(func=cmd_tabs)

    s = sub.add_parser("open", parents=[common], help="새 탭 열기")
    s.add_argument("url")
    s.add_argument("--port", type=int)
    s.set_defaults(func=cmd_open)

    s = sub.add_parser("stop", parents=[common], help="CDP 브라우저 닫기")
    s.add_argument("--port", type=int)
    s.add_argument("--profile")
    s.add_argument("--all", action="store_true")
    s.add_argument("--force", action="store_true", help="정상 종료가 안 되면 강제 종료")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("profiles", parents=[common], help="저장된 프로필")
    s.set_defaults(func=cmd_profiles)
    return p


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Refused as e:
        print(f"거부: {e}", file=sys.stderr)
        return EXIT_REFUSED
    except (RuntimeError, OSError, ValueError, urllib.error.URLError) as e:
        print(f"오류: {e}", file=sys.stderr)
        return EXIT_ERR


if __name__ == "__main__":
    sys.exit(main())
