"""화면 문구 군더더기 후보를 찾는다.

판단은 하지 않는다. 사람이 읽을 한국어 문구를 뽑아 규칙에 걸린 것만 후보로 내놓는다.
지울지·줄일지·(?)로 옮길지는 스킬(모델)이 SKILL.md 판단 순서로 정한다.

  python scan.py <파일·폴더...> [--profile profiles/x.json] [--json] [--all]
  python scan.py src --changed-since main     # 그 커밋 이후 바뀐 줄만

표준 라이브러리만 쓴다. 파일을 고치지 않는다.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

HANGUL = re.compile(r"[가-힣]")
EXTS = {".tsx", ".ts", ".jsx", ".js", ".vue", ".svelte", ".html"}
SKIP_PARTS = {"node_modules", "dist", "build", ".git", "e2e", "__tests__", "coverage", ".scratch"}
SKIP_SUFFIX = (".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".d.ts", ".stories.tsx")

# 문자열 리터럴: '...', "...", `...` (한 줄 안)
LITERAL = re.compile(r"""(?P<q>['"`])(?P<s>(?:\\.|(?!(?P=q)).)*?)(?P=q)""")
# 리터럴 앞의 이름: prop= / key: / 함수(
# 코드 줄(대입·선언). 글자 속 ' = '(예: '회색 띠 = 평균')는 코드로 보지 않는다
CODE_LIKE = re.compile(r"""[A-Za-z_$][\w$]*\s*=\s*[{'"\w]|;|\b(const|let|var|return|if|case)\b""")
PROP_BEFORE = re.compile(r"""(?:(?P<prop>[A-Za-z_$][\w$]*)\s*[=:]\s*\{?\s*\[?\s*|(?P<call>[A-Za-z_$][\w$.]*)\s*\(\s*)$""")

# 값을 담는 자리. 여기 문구는 지우지 않고 말투만 본다.
VALUE_PROPS = re.compile(r"^(error|errors|errorMessage|warning|warn|danger|invalid|validation|status|state|count|aria-?label|ariaLabel|alt)$", re.I)
VALUE_CALLS = re.compile(r"(toast\.error|showError|setError|alert|throw|Error|reject|warn)$")
# 설명을 담는 자리
EXPLAIN_PROPS = re.compile(r"^(subtitle|sub|description|desc|hint|helper|helperText|caption|note|notice|info|guide|explanation|points|help|tooltip|title)$", re.I)


@dataclass
class Rule:
    id: str
    category: str
    action: str          # delete | shorten | move_to_tooltip | reword | check
    pattern: re.Pattern
    weight: int = 2      # 3 거의 확실, 2 볼 만함, 1 말투
    where: str = "any"   # any | explain | body | title
    why: str = ""


def R(id, category, action, pattern, weight=2, where="any", why=""):
    return Rule(id, category, action, re.compile(pattern), weight, where, why)


GENERAL_RULES = [
    # 지우기 계열
    R("ok-status", "ok-status-text", "delete", r"^\s*(문제\s?없음|이상\s?없음|모두 정상|정상입니다|[가-힣]{1,4} ?[가-힣]{0,4} 없음)\s*[.]?\s*$", 3, why="정상은 아이콘·빈 칸으로. 글자로 알리지 않는다"),
    R("ui-howto", "ui-howto", "delete", r"(마우스를 올리면|올리면|누르면|클릭하면|선택하면|끌어서|드래그|펼치면|체크하면|탭하면).{0,50}(보입니다|보여|열립니다|뜹니다|됩니다|수 있습니다|바뀝니다|이동합니다|표시됩니다|나타납니다)", 3, why="조작법 설명은 화면이 이미 알려 준다"),
    R("reassure", "reassure", "delete", r"(보존됩니다|그대로 (남|유지)|사라지지 않|걱정|안심|영향을 주지 않|바뀌지 않습니다)", 2, why="안심시키는 문장"),
    R("mechanism", "info-box", "move_to_tooltip", r"^(?=.{25,}).*(하면|되면|이면).{0,60}(됩니다|합니다|않습니다|납니다)[.]?$", 2, "body", why="작동 원리 설명. 지우거나 화면 (?) 한 줄로"),
    R("explain-slot", "card-subtitle", "move_to_tooltip", r"[가-힣].*(다|요)[.]?\s*$", 2, "explain", why="부제·안내·힌트 자리의 문장"),
    R("multi-sentence", "overexplain", "shorten", r"(다|요)\.\s+\S.*(다|요)\.?\s*$", 2, why="두 문장 이상. 요청 한 문장으로"),
    R("long", "overexplain", "shorten", r"^(?=[^\n]{48,}).*[가-힣]", 1, "body", why="긴 본문 문구"),
    R("dev-note", "internal-dev-note", "check", r"(다음 단계에서|붙입니다|붙일 예정|정해지면 연결|연결합니다|서버(를|와|에)? ?(연결|연동)|API|미연동|목업|mock|TODO|추후|나중에 (연결|붙))", 2, why="개발 사정. 화면에 두지 않는다(사용자가 따로 정했으면 그대로)"),
    R("hedge", "hedge", "shorten", r"(수 있습니다|수 있어요|해 보세요|해 봅니다|해 보십시오|볼 수 있)[.]?$", 2, why="가능형·권유형. 단정형으로"),
    R("hype", "hype", "delete", r"(손쉽게|간편하게|한눈에|효율적으로|효과적으로|스마트하게|최적의|다양한|원활(한|하게)|편리하게|빠르게|똑똑하게|도와드립니다|도와줍니다|살펴보세요|확인해 보세요)", 3, why="광고 투 수식어(AI 티)"),
    R("empty-yet", "empty-state", "shorten", r"(^|\s)아직 .*없습니다|(찾는|맞는|검색된) [가-힣 ]*없습니다", 2, why="'아직' 빼고 '등록된 X가 없습니다'"),
    R("question-title", "question-title", "reword", r"(까요|습니까|나요)\?\s*$", 2, "title", why="제목은 명사구. 질문은 본문·버튼에"),
    R("title-sentence", "sentence-to-label", "reword", r"(합니다|하세요|해 주세요|입니다|습니다)[.]?\s*$", 1, "title", why="제목·라벨은 명사구"),
    R("exclaim", "exclaim", "delete", r"!\s*$|[\U0001F300-\U0001FAFF☀-➿]", 2, why="느낌표·이모지"),
    R("deictic", "deictic-this", "reword", r"^(이 (화면|페이지|메뉴|부서|카드)|여기(에서|서)는?) ", 1, why="'이 화면에서' 같은 지시어"),
    R("first-person", "first-person", "reword", r"(우리 |저희|^내 |\s내 [가-힣]|^나$|나의|제가 |알려 드|드립니다)", 1, why="1인칭·말 거는 어투"),
    R("negation", "negation-to-scope", "reword", r"(하지 않습니다|되지 않습니다|할 수 없습니다|않습니다)[.]?$", 1, "body", why="부정 나열은 적용 범위로(오류 문구는 그대로)"),
    R("symbol", "symbol-shorthand", "reword", r"\S\s(=|×|›|→)\s\S", 1, why="기호로 이은 문장은 말로"),
    R("comma-connective", "comma-connective", "reword", r"[가-힣](고|며|면|서|지만|는데|니까|려면),\s", 1, why="연결어미 뒤 쉼표"),
    R("casual-ending", "polite-ending", "reword", r"(어요|아요|해요|예요|이에요|네요|죠)[.?!]?\s*$", 1, why="해요체. 업무 화면 말투와 맞춘다"),
]


@dataclass
class Hit:
    file: str
    line: int
    text: str
    slot: str            # literal | jsx
    prop: str            # 리터럴 앞 이름 (없으면 "")
    value_slot: bool     # 상태·오류 자리
    rules: list = field(default_factory=list)
    score: int = 0


def load_profile(path: str | None) -> list[Rule]:
    if not path:
        return []
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for r in data.get("rules", []):
        out.append(Rule(r["id"], r.get("category", "term"), r.get("action", "reword"),
                        re.compile(r["pattern"]), int(r.get("weight", 1)), r.get("where", "any"),
                        r.get("why", "") + (f" → {r['suggest']}" if r.get("suggest") else "")))
    return out


def iter_files(paths: list[str]):
    for p in paths:
        path = Path(p)
        if path.is_file():
            yield path
            continue
        for f in path.rglob("*"):
            if not f.is_file() or f.suffix not in EXTS:
                continue
            if SKIP_PARTS & set(f.parts) or f.name.endswith(SKIP_SUFFIX):
                continue
            yield f


def changed_lines(rev: str, file: Path) -> set[int] | None:
    try:
        out = subprocess.run(["git", "diff", "-U0", rev, "--", str(file)], capture_output=True,
                             text=True, encoding="utf-8", cwd=file.parent).stdout
    except OSError:
        return None
    lines: set[int] = set()
    for m in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out, re.M):
        start, n = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + n))
    return lines


def is_comment(line: str) -> bool:
    s = line.strip()
    return s.startswith(("//", "/*", "*", "{/*", "<!--")) or s.startswith("import ")


def extract(path: Path):
    try:
        src = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return
    for no, line in enumerate(src.splitlines(), 1):
        if not HANGUL.search(line) or is_comment(line):
            continue
        code = line.split("//")[0] if "://" not in line else line
        taken = []
        for m in LITERAL.finditer(code):
            s = m.group("s")
            taken.append(m.span())
            if not HANGUL.search(s):
                continue
            before = PROP_BEFORE.search(code[: m.start()])
            prop = (before.group("prop") or before.group("call") or "") if before else ""
            yield no, s, "literal", prop
        rest = list(code)
        for a, b in taken:
            rest[a:b] = " " * (b - a)
        rest_s = "".join(rest)
        # JSX 글자: 태그를 걷어 내고, {식} 밖에 한글이 남으면 문구로 본다
        t = re.sub(r"<[^<>]*>", " ", rest_s)
        outside = re.sub(r"\{[^{}]*\}", " ", t)
        if HANGUL.search(outside) and not CODE_LIKE.search(outside):
            yield no, re.sub(r"\s+", " ", t).strip(), "jsx", ""


def where_ok(rule: Rule, hit: Hit) -> bool:
    if rule.where == "any":
        return True
    if rule.where == "explain":
        return bool(EXPLAIN_PROPS.match(hit.prop)) and hit.prop.lower() not in ("title",)
    if rule.where == "title":
        return hit.prop.lower() in ("title", "heading", "header", "label")
    if rule.where == "body":
        return not hit.value_slot
    return True


def scan(paths, profile=None, since=None, include_all=False):
    rules = GENERAL_RULES + load_profile(profile)
    hits: list[Hit] = []
    for f in iter_files(paths):
        only = changed_lines(since, f) if since else None
        for no, text, slot, prop in extract(f):
            if only is not None and no not in only:
                continue
            value = bool(VALUE_PROPS.match(prop) or VALUE_CALLS.search(prop))
            h = Hit(str(f).replace("\\", "/"), no, text, slot, prop, value)
            for r in rules:
                if where_ok(r, h) and r.pattern.search(text):
                    # 값 자리에서는 지우기 규칙을 말투 확인으로 낮춘다
                    action = r.action
                    if value and action in ("delete", "move_to_tooltip", "shorten"):
                        action = "check"
                    h.rules.append({"id": r.id, "category": r.category, "action": action, "why": r.why})
                    h.score += r.weight if action != "check" else 1
            if h.rules or include_all:
                hits.append(h)
    return hits


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--profile", help="프로젝트 규칙 JSON (용어·동사 대응)")
    ap.add_argument("--changed-since", dest="since", help="이 커밋 이후 바뀐 줄만")
    ap.add_argument("--json", action="store_true", help="JSON 줄로 출력")
    ap.add_argument("--all", action="store_true", help="규칙에 안 걸린 한국어 문구도 출력")
    ap.add_argument("--min-score", type=int, default=1)
    a = ap.parse_args(argv)
    hits = [h for h in scan(a.paths, a.profile, a.since, a.all) if a.all or h.score >= a.min_score]
    hits.sort(key=lambda h: (-h.score, h.file, h.line))
    if a.json:
        for h in hits:
            print(json.dumps(asdict(h), ensure_ascii=False))
        return
    if not hits:
        print("후보 없음")
        return
    for h in hits:
        tags = ", ".join(f"{r['category']}→{r['action']}" for r in h.rules) or "-"
        slot = f"{h.prop}=" if h.prop else h.slot
        print(f"{h.file}:{h.line}  [{h.score}] {slot} \"{h.text}\"\n    {tags}")
    print(f"\n후보 {len(hits)}개 (점수 높은 순). 점수 3 이상은 거의 확실, 1은 말투만.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
