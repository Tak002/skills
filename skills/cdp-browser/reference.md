# cdp-browser 참고

## 1. 개념

### 확장 방식과 무엇이 다른가

| | CDP (이 스킬) | 브라우저 확장 (claude-in-chrome 등) |
| --- | --- | --- |
| 붙는 위치 | 브라우저 프로세스에 **바깥에서** WebSocket 으로 | 페이지 안에 스크립트를 주입 |
| 쿠키 | HttpOnly 포함 전부 (`Network.getCookies`, `context.cookies()`) | `document.cookie` 범위만, HttpOnly 불가 |
| 네트워크 | 모든 요청·응답 본문 | 제한적 |
| 무거운 SPA (Nexacro·GWT 등) | 페이지가 무거워도 연결이 영향을 덜 받는다 | 확장이 같이 멈춰 스크린샷·탐색이 타임아웃 나기도 한다 |
| 준비 | 전용 프로필로 새 창 + 로그인 1회 | 평소 브라우저 그대로 |

### 포트 · 프로필 · 인스턴스

- `--remote-debugging-port` 는 **인스턴스 단위**로 열린다. 탭 하나만 열리는 게 아니다. `http://127.0.0.1:<포트>/json/list` 가 그 인스턴스의 모든 타겟(탭·iframe·worker)이다.
- 인스턴스는 `--user-data-dir`(프로필 폴더)로 갈린다. 같은 폴더로 두 번 실행하면 두 번째 프로세스는 첫 번째에 합쳐지고 사라진다. 이때 두 번째의 포트 인자는 무시된다.
  - 그래서 여러 개를 띄우려면 `9222 + 프로필 A`, `9223 + 프로필 B` 처럼 **포트와 프로필을 함께** 나눈다. 스크립트는 프로필을 생략하면 `p<포트>` 를 쓴다.
  - 프로필 폴더가 디버깅 포트 없이 이미 열려 있으면 스크립트가 거부한다 (새 실행이 거기 합쳐져 포트가 안 열리므로).
- 프로필이 다르면 쿠키·로그인도 따로다. 서비스 둘을 동시에 보거나, 같은 서비스를 다른 계정으로 비교할 때 쓴다.
- 브라우저는 디버깅 포트를 `127.0.0.1` 에만 연다. 같은 PC 의 로컬 프로세스는 아무거나 붙을 수 있다.
- Chrome 136 부터 기본 프로필(평소 쓰는 user-data-dir)에서는 `--remote-debugging-port` 가 무시된다. 전용 프로필이 필수다.

## 2. 붙기

### Python Playwright (기본)

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
    ctx = browser.contexts[0]            # 사용자가 로그인한 기본 컨텍스트
    page = ctx.pages[0]                  # 열려 있는 탭들
    ctx.on("dialog", lambda d: None)     # 3절: 대화상자를 자동으로 닫지 않게

    cookies = ctx.cookies()              # HttpOnly 포함
    page.on("response", lambda r: print(r.request.method, r.status, r.url))
    page.reload()
    # 본문: r.body() / r.json(), 요청 본문: r.request.post_data
# with 블록만 끝내면 연결만 끊기고 브라우저·로그인은 그대로 남는다. browser.close() 는 부르지 않는다.
```

- 설치: `pip install playwright` (브라우저 바이너리 설치는 필요 없다. 이미 떠 있는 브라우저에 붙는다).
- 새 컨텍스트(`browser.new_context()`)를 만들면 로그인이 없는 빈 컨텍스트다. 로그인 세션은 `browser.contexts[0]` 에 있다.

### 원시 CDP (Playwright 가 못 잡을 때)

- 브라우저 레벨 WebSocket: `GET /json/version` 의 `webSocketDebuggerUrl`. 탭 레벨: `GET /json/list` 의 각 `webSocketDebuggerUrl`.
- Python 은 `pip install websocket-client`, Node 22+ 는 내장 `WebSocket`. 명령 하나만 보내면 되면 이 스킬의 `scripts/cdp.py` 의 `ws_call(ws_url, method, params)` 를 import 해서 써도 된다.
- 자주 쓰는 명령: `Network.enable`, `Network.getCookies`, `Network.getResponseBody`, `Network.getRequestPostData`, `Runtime.evaluate`, `Target.setAutoAttach`, `Target.getTargets`.
- `--remote-allow-origins` 없이도 붙는다. Origin 헤더를 보내지 않는 클라이언트(Python·Node·Playwright)는 검사 대상이 아니다. 이 옵션을 `*` 로 열면 아무 웹 페이지나 이 포트를 조작할 수 있게 되니 붙이지 않는다.

## 3. 함정

- **대화상자 자동 취소.** Playwright 연결에 `dialog` 리스너가 없으면 `confirm`·`alert` 를 자동으로 닫는다(dismiss). 감시만 하는 연결이 있으면 사용자가 누른 "파일을 받으시겠습니까?" 같은 확인창이 취소돼 요청이 안 나간다. 감시 연결에는 `ctx.on("dialog", lambda d: None)` 를 건다.
- **`window.open` 팝업을 못 잡는 경우.** `connect_over_cdp` 에서 팝업의 `popup`·`context.on("page")` 이벤트가 안 뜨고 그 팝업의 네트워크가 안 보이는 사이트가 있다. 이때는 원시 CDP 로 브라우저 레벨에서 `Target.setAutoAttach {autoAttach: true, waitForDebuggerOnStart: true, flatten: true}` → `Target.attachedToTarget` 마다 그 세션에 `Network.enable` + `Runtime.runIfWaitingForDebugger` → `Network.requestWillBeSent` 로 받는다. 요청 본문이 이벤트에 없으면 `Network.getRequestPostData`.
- **`Connection closed while reading from the driver`.** 교차 출처 iframe 이 많은 페이지에서 `connect_over_cdp` 가 연속으로 끊기기도 한다. 원시 CDP(`/json/list` 의 탭 WebSocket + `Runtime.evaluate`)로 우회한다.
- **`route.fetch()` 재전송 실패.** 쿠키 헤더에 특수 문자가 있으면 Playwright 의 재전송이 헤더 오류로 실패하는 사이트가 있다. 페이지 안에서 `fetch()` 를 `Runtime.evaluate`/`page.evaluate` 로 실행한다.
- **Brave Shields.** 사이트가 이상하게 동작하면 그 사이트의 Shields 를 끄거나 `--browser edge`/`chrome` 으로 띄운다.
- **Windows 종료.** `taskkill /T` 는 `/F` 없이는 Chromium 자식 프로세스를 못 죽이고, `/T` 없는 닫기 요청은 Brave 가 무시하기도 한다. 그래서 `stop` 은 CDP `Browser.close` 로 닫고, 안 되면 `--force`(`taskkill /T /F`)만 쓴다. 강제 종료는 마지막 순간의 쿠키를 저장하지 못할 수 있다.
- **처음 띄운 프로필.** 저장된 비밀번호·인증서 설정이 없으므로 로그인은 그 창에서 한 번 새로 한다. 이후에는 같은 `--profile` 로 띄우면 유지된다 (세션 쿠키만 쓰는 사이트는 창을 닫으면 풀린다).

## 4. 프로필 폴더 · 환경 변수

| 항목 | 기본값 |
| --- | --- |
| 프로필 폴더 | Windows `%LOCALAPPDATA%\cdp-browser\profiles\<이름>` · macOS `~/Library/Application Support/cdp-browser/profiles/<이름>` · Linux `$XDG_DATA_HOME`(없으면 `~/.local/share`)`/cdp-browser/profiles/<이름>` |
| `CDP_BROWSER_HOME` | 위 `cdp-browser` 폴더를 바꾼다 |
| `CDP_BROWSER` | 기본 브라우저 (`brave`·`chrome`·`edge`·실행 파일 경로). 없으면 brave → chrome → edge 순으로 설치된 것 |
| 포트 범위 | 자동 선택·탐색은 9222~9299 |

- `--user-data-dir <경로>` 로 위 폴더 밖의 프로필을 그대로 쓸 수 있다 (예: 손으로 띄우던 기존 CDP 프로필). `list` 에는 그 경로가 그대로 나온다.
- 실행 인자: `--remote-debugging-port=<포트> --user-data-dir=<폴더> --no-first-run --no-default-browser-check --new-window <URL>`. 스크립트가 끝나도 브라우저가 살아 있게 떼어서 띄운다 (Windows 는 `DETACHED_PROCESS` + Job 탈출).
- `list` 는 명령줄에 `--remote-debugging-port` 가 있는 브라우저 프로세스와 9222~9299 의 응답을 합쳐 보여 준다. `--remote-debugging-port=0` 으로 뜬 것은 프로필의 `DevToolsActivePort` 파일에서 실제 포트를 읽는다.

## 5. 테스트

```powershell
python -m unittest discover -s <skill>/tests -q
```

브라우저 없이 도는 단위 테스트다 (명령줄 파싱, 프로필 경로, 포트 판정, 가짜 WebSocket 서버로 프레임 송수신). 실제 브라우저 확인은 `launch --profile 시험이름` → `tabs` → `open` → `stop` → 프로필 폴더 삭제 순으로 한다.
