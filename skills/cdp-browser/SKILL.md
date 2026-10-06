---
name: cdp-browser
description: 원격 디버깅 포트(CDP, Chrome DevTools Protocol)를 연 브라우저 창을 전용 프로필로 띄우고 관리한다. 사용자가 그 창에서 직접 로그인하면 에이전트가 Playwright connect_over_cdp·원시 CDP 로 붙어 API·네트워크·쿠키(HttpOnly 포함)를 분석한다. 포트(9222, 9223…)·프로필 단위로 여러 개를 동시에 띄우고, 떠 있는 것·탭 목록·새 탭·종료·프로필 목록을 다룬다. Brave→Chrome→Edge 자동 선택. "cdp 창 띄워줘", "cdp 브라우저 하나 더 띄워줘", "디버깅 포트로 브라우저 열어줘", "API 분석하게 브라우저 띄워줘, 로그인은 내가 할게", "9223 으로 하나 더", "다른 계정으로 cdp 하나 더", "떠 있는 cdp 뭐 있어", "cdp 창 닫아줘" 같은 요청에 사용.
---

# cdp-browser

원격 디버깅 포트를 연 브라우저를 **전용 프로필**로 띄운다. 로그인은 사용자가 그 창에서 하고, 에이전트는 바깥에서 CDP 로 붙어 분석한다.

- 포트는 **브라우저 인스턴스(= 프로필) 단위**다. 붙으면 그 인스턴스의 모든 창·탭·팝업·iframe·쿠키가 보인다. 평소 쓰는 브라우저와 다른 프로필은 보이지 않는다.
- 프로필 하나에 인스턴스 하나다. 여러 개를 띄우려면 프로필을 나눈다 (같은 프로필로 다시 실행하면 기존 창에 합쳐지고 포트가 열리지 않는다).
- 스크립트: `python <skill>/scripts/cdp.py <명령>`. `<skill>` 은 이 SKILL.md 가 있는 폴더다. Python 3.10+ 표준 라이브러리만. Windows 에서는 `python3`(스토어 스텁)가 아니라 `python`.
- 모든 명령에 `--json`. 종료 코드: **0** 성공 · **1** 오류 · **2** 거부(포트·프로필 충돌, 브라우저 없음, 대상 없음).

## 띄우기 (launch)

1. 먼저 떠 있는 것을 본다. 사용자가 이미 로그인해 둔 창이 있을 수 있다.

   ```powershell
   python <skill>/scripts/cdp.py list
   ```

   같은 용도의 창이 이미 있으면 새로 띄우지 말고 그 포트를 쓸지 묻는다. "하나 더" 라고 했으면 새로 띄운다.
2. 프로필 이름을 정한다. 서비스·계정이 드러나면 영문 kebab-case 로 붙인다 (`--profile shop-admin`, `--profile erp-test`). 같은 이름으로 다시 띄우면 로그인이 유지된다. 일회성이면 생략한다 (`p<포트>`).
3. 띄운다. `--port` 를 생략하면 9222 부터 빈 포트를 고른다.

   ```powershell
   python <skill>/scripts/cdp.py launch --profile shop-admin --url https://example.com/login
   python <skill>/scripts/cdp.py launch                       # 일회성: 빈 포트 + 프로필 p<포트>
   python <skill>/scripts/cdp.py launch --port 9223 --browser edge
   ```

   같은 프로필이 이미 CDP 로 떠 있으면 새로 띄우지 않고 그 인스턴스를 돌려준다 (`--url` 은 새 탭으로 연다). 마지막 줄은 `CDP: http://127.0.0.1:<포트>`.
4. 사용자에게 포트·프로필·브라우저를 알리고 **"그 창에서 로그인해 주세요"** 라고 한다. 비밀번호·인증서 암호·OTP 는 사용자가 입력한다. 에이전트가 대신 입력하지 않는다.
5. 사용자가 로그인을 마쳤다고 하면 붙어서 분석한다. 붙는 방법과 함정은 [reference.md](reference.md) 2~3절.

## 보기 (list · tabs · open · profiles)

```powershell
python <skill>/scripts/cdp.py list                         # 포트·브라우저·프로필·PID·탭 수
python <skill>/scripts/cdp.py tabs --port 9222             # 탭 제목·URL (--all: iframe·worker 도)
python <skill>/scripts/cdp.py open https://example.com/x --port 9222
python <skill>/scripts/cdp.py profiles                     # 저장된 프로필과 사용 중 여부
```

떠 있는 것이 하나뿐이면 `--port` 를 생략해도 된다. 여러 개면 거부하고 포트 목록을 보여 준다.

## 닫기 (stop)

```powershell
python <skill>/scripts/cdp.py stop --port 9223             # 또는 --profile shop-admin
python <skill>/scripts/cdp.py stop --all                   # 사용자가 "다 닫아줘" 라고 했을 때만
```

CDP `Browser.close` 로 정상 종료한다 (쿠키가 프로필에 저장된다). 사용자가 로그인해 둔 창은 닫기 전에 묻는다. 정상 종료가 안 되면 출력대로 `--force`. 프로필을 지우려면 `profiles` 로 위치를 확인하고, 로그인 정보가 사라진다고 알린 뒤 사용자가 원할 때만 폴더를 지운다.

## 지켜야 할 것

- 디버깅 포트는 `127.0.0.1` 에만 열린다. 이 포트에 붙는 프로세스는 그 프로필의 로그인 세션을 전부 쓸 수 있다. `--remote-debugging-address=0.0.0.0`·`--remote-allow-origins=*` 를 붙이지 않고, 포트를 터널·포워딩(`tailscale serve`, ngrok, `ssh -R` 등)으로 밖에 내놓지 않는다. 다른 기기에서 필요하면 그 기기에서 따로 띄운다.
- 평소 쓰는 기본 프로필로 띄우지 않는다. Chrome 136+ 는 기본 프로필에서 디버깅 포트를 무시하고, 평소 세션 전체가 노출된다. 스크립트는 항상 전용 프로필을 쓴다.
- 이미 떠 있는 일반 브라우저에 포트를 나중에 열 수는 없다. 새 인스턴스를 띄운다.
- 분석이 끝나면 띄운 창을 닫는다 (`stop`). 쓰지 않는 디버깅 포트를 열어 두지 않는다.

## 참고

- [reference.md](reference.md): 1 개념(확장 방식과의 차이, 포트·프로필·인스턴스), 2 붙기(Playwright, 원시 CDP, 쿠키·네트워크 본문), 3 함정(dialog 자동 취소, `window.open` 팝업, 연결 끊김), 4 프로필 폴더·환경 변수, 5 테스트.
