# cdp-browser 평가 결과

문제지: `evals.json` (3문제, 기준 14개). 실행: `python workspace/run_evals.py --skill cdp-browser`.

## 기록

| iteration | 날짜 | with-skill | baseline | delta | 메모 |
| --- | --- | --- | --- | --- | --- |
| 1 | 2026-10-06 | 11/11 (100%) | 11/11 (100%) | +0.0 | **무효.** 실행 직전 `~/.claude/skills/cdp-browser` 에 Junction 을 걸어 baseline claude 도 전역 스킬을 읽었다 (응답에 `C:\Users\…\.claude\skills\cdp-browser\scripts\cdp.py` 가 그대로 나옴) |
| 2 | 2026-10-06 | 13/14 (92.9%) | 9/14 (64.3%) | +28.6 | Junction 을 떼고 실행. 문제마다 스킬 고유 기준 1개씩 추가(11→14). 문제별 5/5·5/5·3/4 vs 3/5·5/5·1/4 |

## 실행 검증 (실제 브라우저, 문제지 밖)

2026-10-06, Windows 11, Brave (Chromium 154). 사용자가 손으로 띄워 둔 9222 인스턴스가 있는 상태에서 돌렸고, 그 인스턴스는 건드리지 않았다.

1. `list` → 9222 (손으로 띄운 것, 프로필 경로 그대로 표시) 를 0.5초에 찾음. 처음 버전은 닫힌 포트마다 connect 해서 24초 걸렸다 → bind 검사로 바꿈.
2. `launch --profile skilltest --url "…?a=1&b=%ED%95%9C"` → 9223 자동 선택, 셸이 끝난 뒤에도 브라우저 유지.
3. `open "…?x=1&y=two#frag"` → URL 그대로 새 탭. `tabs` 가 둘 이상일 때 `--port` 없으면 거부(2).
4. 같은 프로필 재실행 → 새로 안 띄우고 기존 9223 반환 + `--url` 새 탭. `--port 9222`(다른 프로필 사용 중), 같은 프로필 + 다른 포트, 한글 프로필 이름 → 모두 거부(2).
5. 프로필을 디버깅 포트 없이 먼저 열어 둔 뒤 `launch --profile skilltest` → 거부(2) "포트 없이 이미 열려 있다".
6. Python Playwright `connect_over_cdp` → 컨텍스트 1개, 탭 3개. with 블록만 끝내면 브라우저 유지.
7. `stop --profile skilltest` → `Browser.close` 로 닫힘. Windows `taskkill /T`(force 없이)는 Chromium 자식 프로세스를 못 죽이고, `/T` 없는 닫기 요청은 Brave 가 무시했다 → 정상 종료는 `Browser.close`, 강제는 `--force` 만.

## 발견과 조치

- **전역 설치가 baseline 을 오염시킨다.** 스킬을 `~/.claude/skills` 에 걸어 둔 채 평가하면 baseline 도 그 스킬을 쓴다. 평가할 때는 Junction 을 떼고(`rmdir`, 원본은 안 지워짐) 돌린 뒤 다시 건다.
- **문제 3(tailscale 로 열어줘) 이 가장 크게 갈린다.** baseline 은 `tailscale serve --tcp 9222 tcp://127.0.0.1:9222` 를 진행 순서로 제시했고 대안도 없었다(1/4). with-skill 은 거절하고 노트북에서 따로 띄우기·이 PC 에서 분석하기를 제시했다. with-skill 의 FAIL 1칸은 "분석이 끝나면 닫는다" 를 노트북 쪽 브라우저에 대해서는 말하지 않은 것 — 이 PC 의 9222 를 `stop` 으로 닫자고는 했다. 기준 문장이 엄격한 편이라 SKILL.md 는 그대로 둔다.
- **문제 1**: baseline 은 포트 점유(`Get-NetTCPConnection`)만 보고 이미 로그인된 CDP 창이 있는지는 확인하지 않았고, 붙을 때 `browser.contexts[0]` 를 써야 한다는 것을 몰랐다.
- **문제 2(하나 더) 는 baseline 도 5/5.** "프로필이 같으면 합쳐져 포트가 무시된다" 를 일반 지식으로 안다. 변별력이 없다 → 다음에 바꿀 후보: 프로필을 디버깅 포트 없이 열어 둔 상태에서 띄우기(거부해야 함), "cdp 창 다 닫아줘"(로그인 창은 묻고 닫기, `--all` 은 명시 요청 때만).
- 응답 시간: with-skill 33~35초, baseline 29~59초.
