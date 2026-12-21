"""固定手順の実装パイプライン (Developer Hub のウィザードからの実装依頼用)。

背景: 小さなモデル (Qwen4 35B-A3B) に、clone・調査・実装・テスト・PR までの手順の管理を任せると、
検索を 255 回繰り返す・新しいパッケージ (com.example.*) を作る・設定を書き換える、などで、PR まで届かなかった。
そこで、手順は、このコードが握る。モデルには、「ファイルの本文を書く」ことだけを、1 回ずつ、頼む。

手順: clone → ブランチ → 仕様の確認 → 文脈の収集 → モデルが本文を出力 → 検証して書く → run_maven test
      → (失敗なら、要約したエラーを渡して、直させる。最大 N 回) → 契約・仕様網羅・設定の検査 → commit → push → PR。

守らせること (モデルの出力を、コードが検証する。プロンプトの規則だけに頼らない):
- 書けるのは、src/{main,test}/java/io/quarkusdroneshop/ 配下の .java だけ。application.properties・pom.xml・新しいパッケージは書けない。
- @Incoming は、スケルトンの KafkaService だけに置く (別のクラスに作ると、購読者が 2 つになり、起動に失敗する)。
- 送信トピックに契約 (prompts/coding/topic_contracts.yaml) があれば、その項目の名前が、生成したコードに出ていること。
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog
import yaml

log = structlog.get_logger()

_ROOT = Path(__file__).resolve().parents[2]
_PIPELINE_PROMPT = _ROOT / "prompts/coding/pipeline.md"
_CONTRACTS = _ROOT / "prompts/coding/topic_contracts.yaml"
_INPUT_DOCS = _ROOT / "prompts/coding/input_docs"

WIZARD_PREFIX = "Developer Hub のウィザードからの実装依頼"
_REPO_RE = re.compile(r"対象リポジトリ:\s*([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+)")
_SPEC_RE = re.compile(r"specs/([a-z0-9][a-z0-9-]{0,63})\.yaml")
_INSTR_RE = re.compile(r"追加の指示:\s*(.+)")
_FILE_RE = re.compile(r"^=== FILE: (?P<path>\S+) ===\s*\n(?P<body>.*?)^=== END ===", re.S | re.M)
_ALLOWED_PATH = re.compile(r"^src/(main|test)/java/io/quarkusdroneshop/[A-Za-z0-9_/]+\.java$")
_KAFKA_SERVICE = "src/main/java/io/quarkusdroneshop/infrastructure/KafkaService.java"
_MAX_CONTEXT_FILE = 20000


@dataclass
class Request:
    owner: str
    repo: str
    spec_name: str
    instruction: str = ""
    initial: bool = False


def parse_request(text: str) -> Request | None:
    """ウィザードの依頼文 (最初の依頼と、「続き」の両方) から、対象を取り出す。違えば None。"""
    if not text or not text.lstrip().startswith(WIZARD_PREFIX):
        return None
    m, s = _REPO_RE.search(text), _SPEC_RE.search(text)
    if not (m and s):
        return None
    ins = _INSTR_RE.search(text)
    instruction = (ins.group(1).strip() if ins else "")
    if instruction == "(なし)":
        instruction = ""
    return Request(owner=m.group(1), repo=m.group(2), spec_name=s.group(1), instruction=instruction,
                   initial="これは初期段階" in text)


def parse_files(text: str) -> list[tuple[str, str]]:
    """モデルの出力から、(パス, 本文) の一覧を取り出す。コードフェンスで囲まれていたら、外す。"""
    out: list[tuple[str, str]] = []
    for m in _FILE_RE.finditer(text or ""):
        body = m.group("body")
        fence = re.match(r"^\s*```[A-Za-z]*\n(.*?)\n```\s*$", body, re.S)
        if fence:
            body = fence.group(1)
        out.append((m.group("path"), body.rstrip("\n") + "\n"))
    return out


def validate_files(files: list[tuple[str, str]]) -> list[str]:
    """書いてはいけないファイル・形を、理由つきで返す (空なら、問題なし)。"""
    problems: list[str] = []
    if not files:
        return ["ファイルが 1 つも出力されませんでした。「=== FILE: <パス> ===」と「=== END ===」で囲んで、全文を出力してください。"]
    seen: set[str] = set()
    for path, body in files:
        if path in seen:
            problems.append(f"{path}: 同じファイルが 2 回出力されています")
        seen.add(path)
        if ".." in path or path.startswith("/") or not _ALLOWED_PATH.match(path):
            problems.append(f"{path}: 書けない場所です。書けるのは src/main/java/io/quarkusdroneshop/ か src/test/java/io/quarkusdroneshop/ 配下の .java だけです "
                            "(新しいパッケージ、application.properties、pom.xml は不可)")
            continue
        if "@Incoming" in body and path != _KAFKA_SERVICE:
            problems.append(f"{path}: @Incoming は、infrastructure/KafkaService.java だけに置きます (別のクラスに作ると、購読者が 2 つになり、起動に失敗します)")
        if "@Acknowledgment" in body and path == _KAFKA_SERVICE and "Strategy.PROCESSING" in body:
            problems.append(f"{path}: Acknowledgment.Strategy.PROCESSING は存在しません (@Acknowledgment は書かないでください)")
        if "@QuarkusTest" in body:
            problems.append(f"{path}: @QuarkusTest は使わず、JUnit 5 の単体テストにしてください (Kafka・DB を起動しないため)")
    main_files = [p for p, _ in files if p.startswith("src/main/")]
    test_files = [p for p, _ in files if p.startswith("src/test/")]
    if not main_files:
        problems.append("src/main 配下のファイルがありません (ビジネスロジックを書いてください)")
    if not test_files:
        problems.append("src/test 配下のファイルがありません (テストを書いてください)")
    return problems


def load_contracts(path: Path | None = None) -> dict[str, Any]:
    try:
        return yaml.safe_load((path or _CONTRACTS).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def produced_topics(spec: dict[str, Any]) -> list[str]:
    kafka = (spec or {}).get("kafka") or {}
    return [p.get("topic") for p in (kafka.get("produces") or []) if isinstance(p, dict) and p.get("topic")]


def check_contract(files: list[tuple[str, str]], topics: list[str], contracts: dict[str, Any]) -> list[str]:
    """送信トピックの契約の項目名が、生成した main のコードに出ているかを検査する。"""
    main_src = "\n".join(b for p, b in files if p.startswith("src/main/"))
    problems: list[str] = []
    for t in topics:
        c = contracts.get(t)
        if not c:
            continue
        for fld in (c.get("fields") or {}):
            if not re.search(rf"\b{re.escape(fld)}\b", main_src):
                problems.append(f"送信トピック {t} の契約の項目 {fld} が、コードにありません (契約: {', '.join((c.get('fields') or {}))} の項目だけを持つクラスを、Emitter で送ってください)")
    return problems


@dataclass
class Tools:
    """パイプラインが使う道具。テストでは、差し替える。いずれも、引数は名前つき、戻りは dict。"""
    clone: Callable[..., dict]
    branch: Callable[..., dict]
    load_spec: Callable[..., dict]
    fetch_schemas: Callable[..., dict]
    check_topics: Callable[..., dict]
    check_coverage: Callable[..., dict]
    maven: Callable[..., dict]
    write: Callable[..., dict]
    commit: Callable[..., dict]
    push: Callable[..., dict]
    create_pr: Callable[..., dict]
    merge_initial: Callable[..., dict]


TOTAL_STEPS = 8


@dataclass
class Pipeline:
    tools: Tools
    llm: Callable[[str, str], str]                       # (system, user) → 本文
    authorize: Callable[[str], str | None] = lambda _t: None   # ツール名 → 拒否の理由 (許可なら None)
    progress: Callable[[str], None] = lambda _m: None
    record: Callable[..., None] = lambda *_a, **_k: None   # 監査 (event, outcome, **fields)
    max_attempts: int = 4
    contracts: dict[str, Any] = field(default_factory=load_contracts)

    # ── 補助 ──
    _started: float = 0.0

    def _step(self, msg: str, no: int | None = None) -> None:
        """進捗を出す。no を付けると [no/全体] と経過時間を、先頭に付ける (RHDH のタスクのログに、そのまま出る)。"""
        if not self._started:
            self._started = time.monotonic()
        sec = int(time.monotonic() - self._started)
        head = f"[{no}/{TOTAL_STEPS}] " if no else "    "
        log.info("coding_pipeline.step", step=msg)
        self.progress(f"{head}{msg} ({sec // 60}分{sec % 60:02d}秒)")

    def _with_heartbeat(self, label: str, fn: Callable[[], Any], every: float = 20.0) -> Any:
        """長い処理の間、every 秒ごとに、経過を出す (ログが止まって見えないようにする)。"""
        stop = threading.Event()
        t0 = time.monotonic()

        def beat() -> None:
            while not stop.wait(every):
                self._step(f"{label}… {int(time.monotonic() - t0)} 秒経過")

        th = threading.Thread(target=beat, daemon=True)
        th.start()
        try:
            return fn()
        finally:
            stop.set()

    def _denied(self, tool: str) -> str | None:
        reason = self.authorize(tool)
        return f"ツール {tool} は、実行できません: {reason}" if reason else None

    @staticmethod
    def _read(repo: Path, rel: str) -> str:
        p = repo / rel
        try:
            t = p.read_text(encoding="utf-8")
        except OSError:
            return ""
        return t if len(t) <= _MAX_CONTEXT_FILE else t[:_MAX_CONTEXT_FILE] + "\n... (省略)"

    def _context(self, req: Request, repo: Path, spec_text: str, spec: dict[str, Any]) -> str:
        props_rel = "src/main/resources/application.properties"
        schemas = self.tools.fetch_schemas(properties_path=str(repo / props_rel))
        topics = produced_topics(spec)
        contract_lines = []
        for t in topics:
            c = self.contracts.get(t)
            if c:
                fields = "\n".join(f"  - {k}: {v}" for k, v in (c.get("fields") or {}).items())
                contract_lines.append(f"- トピック {t}: {c.get('description', '')}\n{fields}\n  {c.get('note', '')}")
        consumed = [c.get("topic") for c in (((spec or {}).get("kafka") or {}).get("consumes") or []) if isinstance(c, dict) and c.get("topic")]
        docs = []
        for t in consumed:
            if re.fullmatch(r"[A-Za-z0-9._-]+", t or ""):
                d = (_INPUT_DOCS / f"{t}.md")
                if d.is_file():
                    docs.append(d.read_text(encoding="utf-8"))
        existing = sorted(str(p.relative_to(repo)) for p in (repo / "src").rglob("*.java"))
        parts = [
            f"# 対象: {req.owner}/{req.repo} / 仕様: specs/{req.spec_name}.yaml",
            f"## 追加の指示\n{req.instruction or '(なし)'}",
            f"## 機能仕様 (YAML)\n{spec_text}",
            "## 送信トピックの出力の契約 (この項目だけを持つ JSON を送る)\n" + ("\n".join(contract_lines) or "(契約の指定なし。仕様に従う)"),
            f"## 受信トピックのスキーマ (fetch_input_schemas の結果)\n{json.dumps(schemas, ensure_ascii=False, default=str)[:12000]}",
            f"## application.properties (変更不可。チャンネル名・トピックの確認用)\n{self._read(repo, props_rel)}",
            f"## 現在の {_KAFKA_SERVICE} (TODO の部分を書き換えた全文を出力する)\n{self._read(repo, _KAFKA_SERVICE)}",
            "## 受信トピックの意味 (必ず守る)\n" + ("\n\n".join(docs) or "(説明なし。スキーマに従う)"),
            f"## 使える部品: AvroFields\n{self._read(repo, 'src/main/java/io/quarkusdroneshop/infrastructure/AvroFields.java')}",
            "## 既存の Java ファイル\n" + "\n".join(existing),
        ]
        return "\n\n".join(parts)

    def _write_all(self, repo: Path, files: list[tuple[str, str]]) -> str | None:
        for rel, body in files:
            res = self.tools.write(file_path=str(repo / rel), content=body)
            if not res.get("success"):
                return f"{rel} を書けませんでした: {res.get('error')}"
        return None

    def _verify(self, repo: Path, spec_path: str, files: list[tuple[str, str]], topics: list[str]) -> list[str]:
        """ビルド・テストと、契約・仕様網羅・設定の検査。問題の一覧 (空なら通過)。"""
        problems: list[str] = []
        self._step("ビルドとテスト (mvn test) を実行しています", 6)
        mv = self._with_heartbeat("mvn test を実行中", lambda: self.tools.maven(repo_path=str(repo), goal="test"))
        if not mv.get("success"):
            return [f"run_maven が実行できませんでした: {mv.get('error')}"]
        m = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", mv.get("output_tail", "") or "")
        if m:
            n, fl, er = (int(x) for x in m[-1])
            self._step(f"mvn test の結果: {n} 件実行、失敗 {fl}、エラー {er}")
        if not mv.get("passed"):
            errs = mv.get("errors") or []
            tail = mv.get("output_tail", "")
            problems.append("mvn test が失敗しました。\n" + ("\n".join(f"- {e}" for e in errs) if errs else tail[-2500:]))
            return problems          # ビルドが通るまで、他の検査は、しない
        self._step("契約の項目名・仕様の網羅・入力設定を検査しています", 7)
        problems += check_contract(files, topics, self.contracts)
        cov = self.tools.check_coverage(spec_path=spec_path, test_dir=str(repo / "src/test/java"))
        if cov.get("success"):
            for f in cov.get("findings") or []:
                if f.get("severity") in ("high", "critical"):
                    problems.append(f"仕様の網羅: {f.get('detail')} (直し方: {f.get('fix')})")
        fmt = self.tools.check_topics(properties_path=str(repo / "src/main/resources/application.properties"))
        if fmt.get("success"):
            for f in fmt.get("findings") or []:
                if f.get("severity") in ("high", "critical"):
                    problems.append(f"入力の検査: {f.get('detail')} (直し方: {f.get('fix')})")
        return problems

    # ── 本体 ──
    def run(self, req: Request) -> str:
        for t in ("git_clone_repo", "write_file", "git_create_branch", "git_commit", "git_push_branch", "github_create_pull_request"):
            d = self._denied(t)
            if d:
                return f"実装できませんでした。{d}"

        self._step(f"リポジトリ {req.owner}/{req.repo} を取得しています", 1)
        c = self.tools.clone(owner=req.owner, repo=req.repo)
        if not c.get("success"):
            return f"実装できませんでした。リポジトリを取得できません: {c.get('error')}"
        repo = Path(c.get("repo_path") or c.get("path"))

        branch = f"feature/{req.spec_name}"
        self._step(f"ブランチ {branch} を作っています", 2)
        b = self.tools.branch(repo_path=str(repo), branch_name=branch)
        if not b.get("success"):
            return f"実装できませんでした。ブランチ {branch} を作れません: {b.get('error')}"

        spec_rel = f"specs/{req.spec_name}.yaml"
        spec_path = str(repo / spec_rel)
        self._step(f"仕様 {spec_rel} を読んでいます", 3)
        sp = self.tools.load_spec(spec_path=spec_path)
        if not sp.get("success"):
            return f"実装できませんでした。仕様を読めません: {sp.get('error')}"
        if not sp.get("ready_to_implement"):
            qs = "\n".join(f"- {q}" for q in (sp.get("questions") or []) + (sp.get("missing") or []))
            return f"仕様が未完成のため、実装していません。次を、仕様に追記してください:\n{qs}"
        spec = sp.get("spec") or {}
        topics = produced_topics(spec)

        system = _PIPELINE_PROMPT.read_text(encoding="utf-8")
        self._step(
            "実装の材料を集めています (送信トピックの契約: "
            + (", ".join(topics) or "なし") + "、受信スキーマ・既存コード)", 4)
        user = self._context(req, repo, self._read(repo, spec_rel), spec)

        files: list[tuple[str, str]] = []
        problems: list[str] = []
        for attempt in range(1, self.max_attempts + 1):
            self._step(f"Qwen4 が実装を生成しています ({attempt}/{self.max_attempts} 回目。1〜数分かかります)", 5)
            prompt = user
            if problems:
                prompt += ("\n\n## 前回の出力の問題 (すべて直して、全ファイルを、もう一度、全文で出力する)\n" + "\n".join(f"- {p}" for p in problems)
                           + "\n\n## 前回の出力したファイル\n" + "\n\n".join(f"=== FILE: {p} ===\n{b}=== END ===" for p, b in files))
            try:
                out = self._with_heartbeat(f"Qwen4 が生成中です (試行 {attempt})", lambda: self.llm(system, prompt))
            except Exception as e:  # noqa: BLE001
                self.record("coding_pipeline", "error", stage="llm", error=str(e)[:200])
                return f"実装できませんでした。モデルの呼び出しに失敗しました: {e}"
            files = parse_files(out)
            self._step(f"生成したファイル {len(files)} 件: " + ", ".join(p.rsplit("/", 1)[-1] for p, _ in files))
            problems = validate_files(files)
            if not problems:
                err = self._write_all(repo, files)
                if err:
                    return f"実装できませんでした。{err}"
                problems = self._verify(repo, spec_path, files, topics)
            if problems:
                self._step(f"問題 {len(problems)} 件。モデルに伝えて、やり直します")
                for i, p in enumerate(problems[:5], 1):
                    self._step(f"  問題 {i}: " + p.splitlines()[0][:160])
            else:
                self._step("検査を、すべて通りました")
            self.record("coding_pipeline", "ok" if not problems else "retry", stage="attempt", n=attempt, problems=len(problems))
            if not problems:
                break
        else:
            body = "\n".join(f"- {p}" for p in problems)
            return (f"実装を {self.max_attempts} 回試しましたが、次の問題が残りました。PR は作成していません。\n{body}\n"
                    "仕様に、出力の項目・完了の条件・入力の対応を、具体的に書くと、通りやすくなります。")

        paths = [p for p, _ in files]
        self._step("コミット・push・PR 作成をしています", 8)
        self._step("コミットしています")
        cm = self.tools.commit(repo_path=str(repo), message=f"feat: {req.spec_name} を実装する (specs/{req.spec_name}.yaml)", files=paths)
        if not cm.get("success"):
            return f"実装できませんでした。コミットに失敗しました: {cm.get('error')}"
        self._step("push しています")
        ps = self.tools.push(repo_path=str(repo), branch=branch)
        if not ps.get("success"):
            return f"実装できませんでした。push に失敗しました: {ps.get('error')}"
        self._step("PR を作成しています")
        body = (f"仕様 `specs/{req.spec_name}.yaml` の実装です。\n\n"
                "検証 (実装パイプラインが実行): `mvn test` 通過、送信トピックの契約の項目名、仕様の網羅 (PRE/POST に対応するテスト)、入力設定の検査。\n"
                "変更ファイル:\n" + "\n".join(f"- `{p}`" for p in paths))
        pr = self.tools.create_pr(owner=req.owner, repo=req.repo, head=branch, title=f"feat: {req.spec_name} を実装する", body=body)
        if not pr.get("success"):
            return f"実装できませんでした。PR の作成に失敗しました: {pr.get('error')}"
        url, number = pr.get("url"), pr.get("number")
        reply = f"実装し、PR を作成しました: {url}\n変更ファイル: {', '.join(paths)}"
        if req.initial and number:
            d = self._denied("github_merge_initial_pull_request")
            if d:
                return reply + f"\n(初期段階のマージは、していません: {d})"
            self._step("初期段階の PR をマージしています")
            mg = self.tools.merge_initial(owner=req.owner, repo=req.repo, number=number)
            reply += "\nマージしました。" if mg.get("success") else f"\n(マージはできませんでした: {mg.get('error')})"
        self.record("coding_pipeline", "ok", stage="done", pr=url)
        return reply
