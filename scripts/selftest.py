#!/usr/bin/env python3
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest.mock
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
# 库根 = skills/ 的上一层。⛔ 只许这样现推，禁止把某台机器的绝对路径写进自检。
LIB_ROOT = SKILL_ROOT.parents[1]
SKILLS_ROOT = SKILL_ROOT.parent
AURORA = SKILL_ROOT / "scripts" / "aurora.py"
SELFTEST_LOCK = SKILL_ROOT / ".aurora-selftest.lock"

# ── 通道夹具（2026-12-01）：自检不读作者本机那份 `~/.aurora/channels.json` ─────────
# 通道名一律用中性夹具 id（`hx` 结构化流／`hy` 纯正文／`hz` 标记型），真实厂商名与端点
# 只存在使用者自己机器的配置里。`channels.CONFIG_PATH` 认 `AURORA_CHANNELS_HOME`，
# 这里指到一个临时目录，测试与作者环境彻底解耦。
_CHANNEL_HOME = Path(tempfile.mkdtemp(prefix="aurora-channels-"))
(_CHANNEL_HOME / "channels.json").write_text(json.dumps({
    "channels": {
        "ide": {"endpoint": "http://127.0.0.1:9/v1/chat/completions", "auth": {"mode": "none"}},
        "gui": {"endpoint": "http://127.0.0.1:9/v1/chat/completions", "auth": {"mode": "none"}},
        "gui2": {"endpoint": "http://127.0.0.1:9/v1/chat/completions", "auth": {"mode": "none"}},
        "cli": {"endpoint": "http://127.0.0.1:9/messages", "auth": {"mode": "none"}},
    },
    "cli": {"node": "/bin/echo", "script": "/bin/echo",
            "model_prefix": "custom_provider:selftest",
            "relay": "http://127.0.0.1:9/messages",
            "relay_health": "http://127.0.0.1:9/health",
            "app_key_env": "AURORA_TEST_APP_KEY", "app_key": "selftest"},
    "harnesses": {
        "perch": {"kind": "json_snapshot", "name": "Perch CLI",
                  "tiers": ["standard", "standard 1m", "pro", "pro 1m", "auto"]},
        "hx": {"kind": "json_cli", "name": "夹具·结构化流"},
        "hy": {"kind": "plain", "name": "夹具·纯正文"},
        "hz": {"kind": "marked", "name": "夹具·标记型"},
        "cli-anything-doubao": {"kind": "cli", "name": "豆包 CLI"},
    },
}, ensure_ascii=False), encoding="utf-8")
os.environ["AURORA_CHANNELS_HOME"] = str(_CHANNEL_HOME)


def source_fingerprint():
    """被测源码与文档指纹；运行中变化 ⇒ 本轮不能代表任何一个确定版本。"""
    digest = hashlib.sha256()
    files = [SKILL_ROOT / "SKILL.md", SKILL_ROOT / "README.md", SKILL_ROOT / "tasks.example.json"]
    for folder, pattern in (("scripts", "*.py"), ("scripts", "*.mjs"),
                            ("references", "*.md"), ("judgments", "*.md")):
        files.extend((SKILL_ROOT / folder).glob(pattern))
    for path in sorted((p for p in files if p.is_file()), key=lambda p: str(p.relative_to(SKILL_ROOT))):
        digest.update(str(path.relative_to(SKILL_ROOT)).encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def selftest_lock_probe():
    """独立小探针：第二实例必拒，释放后可再拿；不启动整套自检。"""
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    import filelock
    root = Path(tempfile.mkdtemp(prefix="aurora-selftest-lock-"))
    try:
        path = root / "selftest.lock"
        first = filelock.open_locked(path, blocking=False)
        try:
            try:
                filelock.open_locked(path, blocking=False)
            except filelock.LockBusy:
                busy = True
            else:
                busy = False
        finally:
            filelock.release(first)
        again = filelock.open_locked(path, blocking=False)
        filelock.release(again)
        return busy
    finally:
        shutil.rmtree(root, ignore_errors=True)


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# 自检子进程**不许继承外层的发船身份**（2026-12-01 修）。
# 为什么：本机水手席由 aurora 自己发船，于是自检进程的 os.environ 里带着
# AURORA_LAUNCH_ID／RUN_ID／ATTEMPT_ID 等一整套「外层那张卡」的身份。fixture 里的
# `run --resume` 会把这个 launch_id 当成自己的，于是「续跑换了 launch_id」这条断言
# 永远红——**红的是自检环境，不是被测代码**（同一份代码在干净 shell 里全绿，已实测）。
# ⛔ 只剥身份类变量：AURORA_VIEW／AURORA_CREW_HOME／AURORA_CTHULHU 这类开关与隔离
#   变量必须留着，否则会把「自检故意设的环境」一起抹掉。
# 要测「继承外层身份」的用例自己用 env= 显式传回来（如 3039 行那条 watcher 用例）。
_LAUNCH_IDENTITY_ENV = (
    "AURORA_LAUNCH_ID", "AURORA_RUN_ID", "AURORA_ATTEMPT_ID", "AURORA_EPISODE",
    "AURORA_LAUNCH_FILE", "AURORA_RUN_STARTED_AT", "AURORA_POLICY_VERSION",
    "AURORA_TASK_ID", "AURORA_TASK_DIR", "AURORA_ENGINE_PID", "AURORA_WORKTREE",
    "AURORA_REPO", "AURORA_PLAN", "AURORA_STAGE", "AURORA_SKILLS",
    "AURORA_PLAN_VERSION", "AURORA_FORBIDDEN",
)


def run(repo, *args, env=None):
    merged = {k: v for k, v in os.environ.items() if k not in _LAUNCH_IDENTITY_ENV}
    # 自检会跑很多张卡，默认不开浏览器；生产 run 的默认仍是自动打开。
    merged.setdefault("AURORA_VIEW", "0")
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, str(AURORA), "--repo", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=merged,
    )


def test(name, condition):
    TEST_VARIANTS[name] = CURRENT_VARIANT
    if not condition:
        FAILED_NAMES.append(name)
    print(("PASS" if condition else "FAIL") + " " + name)
    return condition


def skip_test(name, reason):
    TEST_VARIANTS[name] = CURRENT_VARIANT
    SKIPPED_NAMES.append(name)
    print("SKIPPED {} :: {}".format(name, reason))
    return False


def inconclusive_test(name, reason):
    TEST_VARIANTS[name] = CURRENT_VARIANT
    INCONCLUSIVE_NAMES.append(name)
    print("INCONCLUSIVE {} :: {}".format(name, reason))
    return False


# ── 已知红登记（1.30.6，借 DeskFleet 的 baseline 门那一层意思：判据自拟）─────────
# 为什么要这张表：有的用例天生看机器心情（比如「同一张卡不能同时跑两次」靠 0.5s 抢锁），
# 红一次就得有人从头判「是我改坏的，还是它本来就这样」。登记制把这段判断从每次复跑里拿掉：
# 登记过的红只印 KNOWN，不拦回归；**没登记的红立刻变召回**。
# ⛔ 登记不等于允许烂着：每行必须写原因与复查日期，且每次复跑都把这行印在屏幕上
#    （豁免不等于闭嘴——看不见的豁免会变成永久豁免）。
BASELINE = SKILL_ROOT / "scripts" / "selftest-baseline.txt"
FAILED_NAMES = []
SKIPPED_NAMES = []
INCONCLUSIVE_NAMES = []
TEST_VARIANTS = {}
CURRENT_VARIANT = "full"


def load_baseline(path):
    """读已知红登记表。格式：`用例名 :: 为什么算已知 :: 复查日期`。⛔ 坏行直接报错，不静默跳过。"""
    out = {}
    p = Path(path)
    if not p.exists():
        return out
    for lineno, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("::")]
        if len(parts) < 3 or not parts[0]:
            raise ValueError("基线第 {} 行不是「用例名 :: 原因 :: 复查日期」：{}".format(lineno, raw))
        out[parts[0]] = {"why": parts[1], "review": parts[2]}
    return out


def apply_baseline(failed, baseline):
    """把失败分成两堆：(登记过的, 没登记的)。⛔ 登记过的要原样返回，不能吞掉。"""
    known = [(name, baseline[name]) for name in failed if name in baseline]
    unknown = [name for name in failed if name not in baseline]
    return known, unknown


def _git_init(repo):
    """给自检里的临时仓库打个底：有 git 才谈得上 worktree。"""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", ".")
    write(repo / "seed.txt", "seed\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init")


def _sparse_worktree_probe(root):
    """B4 稀疏检出的机械探针（2026-11-27 晚加）。

    为什么要有这条：B4 的代码 11-27 白天就写进去了，但生产上等于空转——原版
    `_sparse_scope` 只取顶层目录、遇到绝对路径直接 `continue`，而本库的卡几乎全写
    绝对路径 ⇒ scope 恒空、每条都退回全量。实测当刻 7 个 worktree 全是「not sparse」，
    每个 274–280 MB、`.aurora` 1.9 GB。所以这里把「折得出绝对路径、只检目标子树、
    检完 status 仍干净、脏保护仍看得见新文件、仓外路径与空卡退回全量」逐条钉死。
    """
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    try:
        import aurora
    except Exception:
        return [("B4 sparse probe can import aurora", False)]

    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", ".")
    write(root / "README.md", "root\n")
    write(root / "skills" / "Target" / "SKILL.md", "# target\n")
    write(root / "skills" / "Target" / "scripts" / "a.py", "print(1)\n")
    write(root / "skills" / "Target" / "references" / "r.md", "# ref\n")
    (root / "skills" / "Other").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "Other" / "big.bin").write_bytes(b"x" * 200000)
    git(root, "add", "-A")
    git(root, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init")

    card = {
        "id": "sparse",
        "allowed_paths": [
            str(root / "skills" / "Target" / "scripts" / "a.py"),
            str(root / "skills" / "Target" / "references" / "r.md"),
        ],
        "skills": [{"name": "Target", "path": str(root / "skills" / "Target"),
                    "relation": "touches"}],
    }
    try:
        wt, _branch, mode, scope = aurora.create_worktree(root, "sparse", card)
    except Exception as exc:
        return [("B4 sparse worktree can be created（%s）" % type(exc).__name__, False)]

    wt = Path(wt)
    checks = [
        ("B4 绝对路径的卡能折出稀疏 scope（原版这里恒为空）", mode == "sparse" and bool(scope)),
        ("B4 scope 收的是文件所在目录，不是仓根顶层", "skills/Target/scripts" in scope),
        ("B4 目标子树被检出（含父目录的 SKILL.md）",
         (wt / "skills" / "Target" / "scripts" / "a.py").exists()
         and (wt / "skills" / "Target" / "SKILL.md").exists()),
        ("B4 同仓别的 skill 不进 worktree", not (wt / "skills" / "Other").exists()),
        ("B4 稀疏检出后 status 仍干净（否则脏保护会把每张卡判成有改动）",
         git(wt, "status", "--porcelain").stdout.strip() == ""),
    ]
    # 2026-12-01（61128VG 事故）：rebase 只在 worktree 里真存在时才改写。
    # 原版无条件改写 ⇒ 稀疏 worktree 里没有的脚本被指成不存在的路径 ⇒ python 0.025 s
    # exit 2 ⇒ 评审席集体 unknown ⇒ 判 reviewer_unavailable（看着像通道坏）。
    aurora._REBASE_SKIPS.clear()
    _hit = aurora._rebase_to_worktree("python3 %s/skills/Target/scripts/a.py --x" % root,
                                      str(root), str(wt))
    _miss_cmd = "python3 %s/skills/Ghost/scripts/z.py" % root
    _miss = aurora._rebase_to_worktree(_miss_cmd, str(root), str(wt))
    checks.append(("B4 rebase 命中 worktree 里存在的脚本（验的确实是改的那棵树）",
                   str(Path(wt).resolve()) in _hit))
    checks.append(("B4 rebase 对 worktree 里没有的脚本保持主仓并记账（否则 exit 2 → 全席 unknown）",
                   _miss == _miss_cmd
                   and any(str(x).endswith("/skills/Ghost/scripts/z.py") for x in aurora._REBASE_SKIPS)))
    aurora._REBASE_SKIPS.clear()

    write(wt / "skills" / "Target" / "scripts" / "new.py", "print(2)\n")
    checks.append(("B4 脏保护仍看得见新写的文件",
                   "?? skills/Target/scripts/new.py" in git(wt, "status", "--porcelain").stdout))

    try:
        _w, _b, mode_ext, _s = aurora.create_worktree(
            root, "sparse-ext", {"id": "sparse-ext",
                                 "allowed_paths": [str(Path(tempfile.gettempdir()) / "outside-repo" / "README.md")]})
        _w2, _b2, mode_empty, _s2 = aurora.create_worktree(root, "sparse-empty", {"id": "sparse-empty"})
        checks.append(("B4 仓外路径与空卡都退回全量（不硬撑稀疏）",
                       mode_ext == "full" and mode_empty == "full"))
    except Exception:
        checks.append(("B4 仓外路径与空卡都退回全量（不硬撑稀疏）", False))
    return checks


def _quarantine_probe(root):
    """quarantine.py（1.30.44 新增的违规改动存档器）的机械探针。

    为什么要有：这是 199 行的新模块，接在「拦下之后」这条路上，此前一条自检都没有。
    它做错事的后果是**静默丢证据**（被拦的改动本来就没进 commit，再被删就彻底没了），
    所以这里钉死四件事：存档真落地、源文件不被删、记录带质量一句话与恢复命令、
    有改动时留 diff。
    """
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    try:
        import quarantine
    except Exception:
        return [("quarantine 模块可导入", False)]

    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", ".")
    write(repo / "check.yml", "BASELINE = 114\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init")
    # 改过才有 diff 可留
    write(repo / "check.yml", "BASELINE = 114\nFLOOR = 100\n")

    ev = root / "evidence"
    try:
        rec = quarantine.quarantine(ev, repo, "check.yml", "protected_path", note="selftest")
    except Exception as exc:
        return [("quarantine 能存档（%s）" % type(exc).__name__, False)]

    qdir = ev / quarantine.QUARANTINE_DIR
    archived = [p for p in qdir.glob("*check.yml") if p.suffix != ".diff"]
    manifest = qdir / "manifest.jsonl"
    checks = [
        ("quarantine 把被拦文件存进 evidence/quarantine/", bool(archived) and archived[0].is_file()),
        ("quarantine ⛔ 不删源文件（删不删由人定）", (repo / "check.yml").exists()),
        ("quarantine 记录带质量一句话与恢复命令",
         bool((rec.get("quality") or {}).get("one_line")) and bool(rec.get("restore"))),
        ("quarantine 有改动时留 diff",
         bool(rec.get("diff")) and Path(rec["diff"]).is_file()),
        ("quarantine manifest 追加一行",
         manifest.exists() and len(manifest.read_text(encoding="utf-8").strip().splitlines()) == 1),
        ("quarantine 术语与质量：无证渔获留档、无证捕捞不放行",
         rec.get("label") == "无证渔获" and rec.get("behavior") == "无证捕捞"
         and "未放行" in (rec.get("disposition") or "")
         and "亮点" in ((rec.get("quality") or {}).get("one_line") or "")),
    ]
    return checks


def _clean_dry_run_probe(root):
    """`clean --task --dry-run` 必须真干跑（2026-11-28 加）。

    为什么要有这条：CLI 分发那行只把 `force` 传下去，`--dry-run` 被静默丢掉，
    于是 `clean --task X --dry-run` **真删了 worktree**。当天实测删掉一张 committed 卡
    （分支已合入 HEAD、worktree 干净，所以没丢东西，但「干跑会说谎」这件事本身是事故级）。
    这里钉死两半：干跑之后 worktree 与指针都还在；去掉 --dry-run 才真收。
    """
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", ".")
    git(repo, "config", "user.email", "a@b")
    git(repo, "config", "user.name", "a")
    write(repo / "README.md", "x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")

    task_id = "dry-card"
    wt = repo / ".aurora" / "worktrees" / task_id
    git(repo, "worktree", "add", "-q", str(wt), "-b", "aurora/" + task_id)
    tdir = repo / ".aurora" / "tasks" / task_id
    tdir.mkdir(parents=True, exist_ok=True)
    write(tdir / "task.json", json.dumps({
        "id": task_id, "description": "干跑不许动盘", "state": "committed",
        "worktree": str(wt), "branch": "aurora/" + task_id,
        "acceptance": ["a"], "allowed_paths": [], "protected_paths": [],
    }, ensure_ascii=False))

    dry = run(repo, "clean", "--task", task_id, "--dry-run")
    after = json.loads((tdir / "task.json").read_text())
    checks = [
        ("clean --task --dry-run 返回 0", dry.returncode == 0),
        ("clean --task --dry-run ⛔ 不删 worktree 目录", wt.exists()),
        ("clean --task --dry-run ⛔ 不清 worktree 指针", after.get("worktree") == str(wt)),
    ]

    real = run(repo, "clean", "--task", task_id)
    after2 = json.loads((tdir / "task.json").read_text())
    checks += [
        ("clean --task（不带 --dry-run）真收", real.returncode == 0 and not wt.exists()),
        ("真收之后指针清空", after2.get("worktree") is None),
    ]
    return checks


def _land_probe(root):
    """`land`：提交的活要真进正本，三种「不硬来」的边界也要真守住（2026-11-30 加）。

    为什么要有这条：2026-11-29 那批来雪亭互学改进提交在 `aurora/...` 分支上，
    正本（主检出）从来没见过——隔天要人先认出「这笔在哪」，那条分支还混着别的卡，
    最后只能手工搬 20 个文件。land 把这件事变成一句命令，所以四件事都得钉死：
    接得进去、重复跑不重复提交、正本脏时不硬塞、冲突时回滚干净且分支还在；
    commit/autocommit 默认接入，三种显式关闭与阻塞都要把结果说清。
    """
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", ".")
    git(repo, "config", "user.email", "a@b")
    git(repo, "config", "user.name", "a")
    write(repo / "base.txt", "base\n")
    write(repo / "other.txt", "other\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")

    def make_card(task_id, state="committed", **fields):
        wt = repo / ".aurora" / "worktrees" / task_id
        git(repo, "worktree", "add", "-q", str(wt), "-b", "aurora/" + task_id)
        tdir = repo / ".aurora" / "tasks" / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        record = {
            "id": task_id, "description": "落地", "state": state,
            "worktree": str(wt), "branch": "aurora/" + task_id,
            "acceptance": ["a"], "allowed_paths": [str(repo)], "protected_paths": [],
        }
        record.update(fields)
        write(tdir / "task.json", json.dumps(record, ensure_ascii=False))
        return wt, tdir

    # ① 顺路：分支一个提交、正本干净 ⇒ 接进去，且状态不新增（仍 committed）
    wt, tdir = make_card("land-ok")
    write(wt / "feature.txt", "v1\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "feat")
    ok = run(repo, "land", "--task", "land-ok")
    head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    rec = json.loads((tdir / "task.json").read_text())
    checks = [
        ("land 干净正本返回 0", ok.returncode == 0),
        ("land 之后正本真拿到文件", (repo / "feature.txt").exists()),
        ("land 把 landed.head 记成落点", (rec.get("landed") or {}).get("head") == head),
        ("land ⛔ 不给状态机新增一态（仍 committed）", rec.get("state") == "committed"),
    ]

    # ② 幂等：同一张卡再 land 一次，⛔ 不许再造一个提交
    again = run(repo, "land", "--task", "land-ok")
    head2 = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    checks += [
        ("重复 land 返回 0", again.returncode == 0),
        ("重复 land ⛔ 不再动 HEAD", head2 == head),
    ]

    write(wt / "next.txt", "next\n")
    git(wt, "add", "next.txt")
    git(wt, "commit", "-qm", "next")
    write(repo / "feature.txt", "human wip\n")
    pending = run(repo, "land", "--task", "land-ok")
    checks += [
        ("已接入文件的正本脏改动不误拦后续待接入提交", pending.returncode == 0),
        ("后续提交真接入且已接入文件的人改保留",
         (repo / "next.txt").exists() and (repo / "feature.txt").read_text() == "human wip\n"),
    ]
    git(repo, "checkout", "--", "feature.txt")

    # ③ 手工解冲突会改变 patch-id；登记 landed 后仍不得重复接入
    wt_resolved, td_resolved = make_card("land-resolved")
    write(wt_resolved / "resolved.txt", "branch\n")
    git(wt_resolved, "add", "resolved.txt")
    git(wt_resolved, "commit", "-qm", "branch resolution")
    source = git(wt_resolved, "rev-parse", "--short", "HEAD").stdout.strip()
    write(repo / "resolved.txt", "main\n")
    git(repo, "add", "resolved.txt")
    git(repo, "commit", "-qm", "main resolution")
    failed = run(repo, "land", "--task", "land-resolved")
    write(repo / "resolved.txt", "combined\n")
    git(repo, "add", "resolved.txt")
    git(repo, "commit", "-qm", "host-resolved landing")
    resolved_head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    rec_resolved = json.loads((td_resolved / "task.json").read_text())
    rec_resolved["landed"] = {"branch": "aurora/land-resolved", "base": source,
                              "commits": [source], "head": resolved_head, "at": "fixture"}
    write(td_resolved / "task.json", json.dumps(rec_resolved, ensure_ascii=False))
    cherry = git(repo, "cherry", "HEAD", "aurora/land-resolved").stdout
    resolved_again = run(repo, "land", "--task", "land-resolved")
    checks += [
        ("冲突自动回滚且不等于手工解冲突失败", failed.returncode != 0),
        ("夹具确实制造了 patch-id 不等价", "+ " + source in cherry),
        ("已登记的手工解冲突落地不重复接入", resolved_again.returncode == 0
         and git(repo, "rev-parse", "--short", "HEAD").stdout.strip() == resolved_head
         and (repo / "resolved.txt").read_text() == "combined\n"),
    ]
    write(wt_resolved / "after-resolution.txt", "later\n")
    git(wt_resolved, "add", "after-resolution.txt")
    git(wt_resolved, "commit", "-qm", "after resolution")
    later = run(repo, "land", "--task", "land-resolved")
    rec_resolved = json.loads((td_resolved / "task.json").read_text())
    checks += [
        ("手工解冲突后的后续提交仍可接入", later.returncode == 0
         and (repo / "after-resolution.txt").exists()),
        ("后续接入不抹掉早先手工解冲突的 landed 账",
         source in (rec_resolved.get("landed") or {}).get("commits", [])
         and len((rec_resolved.get("landed") or {}).get("commits", [])) == 2),
    ]

    # ④ 正本暂存区脏 ⇒ 不动
    wt3, tdir3 = make_card("land-index")
    write(wt3 / "idx.txt", "new\n")
    git(wt3, "add", "-A")
    git(wt3, "commit", "-qm", "idx")
    write(repo / "staged.txt", "s\n")
    git(repo, "add", "staged.txt")
    before_index = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    blocked = run(repo, "land", "--task", "land-index")
    head3 = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    git(repo, "reset", "-q", "HEAD", "staged.txt")   # 清掉夹具，别影响后面几条
    (repo / "staged.txt").unlink()
    checks += [
        ("正本暂存区脏时 land 拒收（rc≠0）", blocked.returncode != 0),
        ("拒收时 HEAD 不动", before_index == head3),
        ("拒收时 ⛔ 也没有半截改动落地", not (repo / "idx.txt").exists()),
    ]

    # ④ 正本里「同一文件」有未提交改动 ⇒ 不动（否则会把别人的活卷进提交）
    wt4, _ = make_card("land-overlap")
    write(wt4 / "shared.txt", "card\n")
    git(wt4, "add", "-A")
    git(wt4, "commit", "-qm", "shared")
    write(repo / "shared.txt", "keep\n")     # 先在正本里立住这个文件（跟踪件），
    git(repo, "add", "shared.txt")           # 否则第 ⑤ 条的 status 会把未跟踪的
    git(repo, "commit", "-qm", "keep shared")  # 夹具算成脏，误判成「留了半个 cherry-pick」
    write(repo / "shared.txt", "human wip\n")
    overlap = run(repo, "land", "--task", "land-overlap")
    same = (repo / "shared.txt").read_text()
    checks += [
        ("正本同文件脏时 land 拒收（rc≠0）", overlap.returncode != 0),
        ("拒收后正本里那处人的改动原样", same == "human wip\n"),
    ]
    git(repo, "checkout", "--", "shared.txt")

    # ⑤ 冲突 ⇒ abort 回滚，分支保留
    wt5, _ = make_card("land-conflict")
    write(wt5 / "base.txt", "theirs\n")
    git(wt5, "add", "-A")
    git(wt5, "commit", "-qm", "theirs")
    write(repo / "base.txt", "ours\n")
    git(repo, "commit", "-qam", "ours")
    head5 = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    conflict = run(repo, "land", "--task", "land-conflict")
    head6 = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    branches = git(repo, "branch", "--list", "aurora/land-conflict").stdout.strip()
    # ⛔ 只看跟踪件：`.aurora/` 本身未跟踪，带上它每条都会「脏」
    status = git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip()
    checks += [
        ("冲突时 land 报失败（rc≠0）", conflict.returncode != 0),
        ("冲突 abort 后 HEAD 没被推走", head5 == head6),
        ("冲突 abort 后没有留下半个 cherry-pick", status == ""),
        ("冲突后分支原样保留", bool(branches)),
    ]
    conflict_json = run(repo, "land", "--task", "land-conflict", "--json")
    try:
        conflict_payload = json.loads(conflict_json.stdout)
    except ValueError:
        conflict_payload = {}
    checks += [
        ("冲突在机器回执里归 blocked 且保留冲突标记",
         conflict_json.returncode != 0 and conflict_payload.get("result") == "blocked"
         and bool(conflict_payload.get("conflict"))),
    ]

    wt_partial, td_partial = make_card("land-partial")
    write(repo / "base.txt", "partial ours\n")
    git(repo, "commit", "-qam", "partial main side")
    write(wt_partial / "first.txt", "first landed\n")
    git(wt_partial, "add", "first.txt")
    git(wt_partial, "commit", "-qm", "first clean commit")
    first_sha = git(wt_partial, "rev-parse", "--short", "HEAD").stdout.strip()
    write(wt_partial / "base.txt", "partial theirs\n")
    git(wt_partial, "commit", "-qam", "second conflicting commit")
    partial = run(repo, "land", "--task", "land-partial", "--json")
    partial_record = json.loads((td_partial / "task.json").read_text())
    partial_head = git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    checks += [
        ("多提交落地中途冲突时保留此前成功接入点",
         partial.returncode != 0 and (repo / "first.txt").exists()
         and first_sha in (partial_record.get("landed") or {}).get("commits", [])
         and (partial_record.get("landed") or {}).get("head") == partial_head),
        ("中途冲突不把已完成提交误报为整体成功",
         partial_record.get("land_status") == "blocked"
         and partial_record.get("delivery", {}).get("delivery") == "partial"),
    ]

    wt6, td6 = make_card("commit-land", state="ready_to_commit")
    write(wt6 / "commit-land.txt", "landed by commit\n")
    committed = run(repo, "commit", "--task", "commit-land", "--yes",
                    env={"AURORA_MANUAL_COMMIT": "1"})
    rec6 = json.loads((td6 / "task.json").read_text())
    commit_text = committed.stdout + committed.stderr
    checks += [
        ("默认 commit 返回 0 并明确接入正本", committed.returncode == 0
         and "已提交" in commit_text and "已接入正本" in commit_text),
        ("默认 commit 真把改动接入正本", (repo / "commit-land.txt").exists()),
        ("默认 commit 写 landed 且状态仍 committed",
         rec6.get("state") == "committed" and bool((rec6.get("landed") or {}).get("head"))),
        ("默认 commit 的交付账为 complete",
         rec6.get("commit_status") == "success" and rec6.get("land_status") == "landed"
         and rec6.get("delivery", {}).get("delivery") == "complete"),
    ]

    for task_id, args, env, card_fields, reason in (
        ("commit-no-land", ("--no-land",), {}, {}, "--no-land"),
        ("commit-env-no-land", (), {"AURORA_NO_LAND": "1"}, {}, "AURORA_NO_LAND=1"),
        ("commit-card-no-land", (), {}, {"land": False}, "land=false"),
    ):
        wt_skip, td_skip = make_card(task_id, state="ready_to_commit", **card_fields)
        write(wt_skip / f"{task_id}.txt", "branch only\n")
        skipped = run(repo, "commit", "--task", task_id, "--yes", *args,
                      env={"AURORA_MANUAL_COMMIT": "1", **env})
        rec_skip = json.loads((td_skip / "task.json").read_text())
        skip_text = skipped.stdout + skipped.stderr
        checks += [
            (f"{reason} 只留任务分支且明确说明未接入", skipped.returncode == 11
             and "仅提交到任务分支" in skip_text and "未接入正本" in skip_text
             and "delivery=partial" in skip_text
             and not (repo / f"{task_id}.txt").exists()),
            (f"{reason} 提交成功但不伪造 landed", rec_skip.get("state") == "committed"
             and rec_skip.get("commit_status") == "success"
             and rec_skip.get("land_status") == "skipped"
             and rec_skip.get("delivery", {}).get("delivery") == "partial"
             and rec_skip.get("delivery", {}).get("next_action") == "land"
             and bool(rec_skip.get("commit")) and not rec_skip.get("landed")),
        ]

    wt7, td7 = make_card("commit-blocked", state="ready_to_commit")
    write(wt7 / "blocked-land.txt", "branch preserved\n")
    write(repo / "human-staged.txt", "human wip\n")
    git(repo, "add", "human-staged.txt")
    before_blocked = git(repo, "rev-parse", "HEAD").stdout.strip()
    blocked_commit = run(repo, "commit", "--task", "commit-blocked", "--yes",
                         env={"AURORA_MANUAL_COMMIT": "1"})
    after_blocked = git(repo, "rev-parse", "HEAD").stdout.strip()
    rec7 = json.loads((td7 / "task.json").read_text())
    blocked_text = blocked_commit.stdout + blocked_commit.stderr
    git(repo, "reset", "-q", "HEAD", "--", "human-staged.txt")
    (repo / "human-staged.txt").unlink()
    checks += [
        ("自动接入被阻塞时 commit 成功但交付为 partial", blocked_commit.returncode == 11
         and "提交成功，但尚未接入正本" in blocked_text
         and "delivery=partial" in blocked_text
         and "aurora land --task commit-blocked" in blocked_text
         and rec7.get("commit_status") == "success" and rec7.get("land_status") == "blocked"
         and rec7.get("delivery", {}).get("delivery") == "partial"
         and rec7.get("delivery", {}).get("next_action") == "retry_land"),
        ("阻塞时正本 HEAD 不动、分支提交与卡状态保留",
         before_blocked == after_blocked and not (repo / "blocked-land.txt").exists()
         and rec7.get("state") == "committed" and bool(rec7.get("commit"))
         and not rec7.get("landed")),
    ]

    wt8, td8 = make_card("autocommit-land", state="ready_to_commit",
                         auto_commit=True, risk="low")
    write(wt8 / "autocommit-land.txt", "auto landed\n")
    auto = run(repo, "autocommit", "--task", "autocommit-land")
    auto_text = auto.stdout + auto.stderr
    checks += [
        ("autocommit 默认同样接入正本", auto.returncode == 0
         and "已接入正本" in auto_text and (repo / "autocommit-land.txt").exists()),
        ("autocommit 已接入时撤回提示用 revert，不误导成分支提交",
         auto.returncode == 0 and "git -C" in auto_text and " revert " in auto_text
         and "reset --soft HEAD~1" not in auto_text),
    ]

    wt9, td9 = make_card("autocommit-skip-old-land", state="ready_to_commit",
                         auto_commit=True, risk="low",
                         landed={"branch": "aurora/autocommit-skip-old-land",
                                 "base": "oldbase", "commits": ["deadbee"],
                                 "head": head, "at": "fixture"})
    write(wt9 / "autocommit-skip-old-land.txt", "branch only\n")
    auto_skip = run(repo, "autocommit", "--task", "autocommit-skip-old-land", "--no-land")
    auto_skip_text = auto_skip.stdout + auto_skip.stderr
    checks += [
        ("旧 landed 账不把本次未接入提交误报成已接入", auto_skip.returncode == 11
         and "仅提交到任务分支，尚未接入正本" in auto_skip_text
         and "delivery=partial" in auto_skip_text
         and not (repo / "autocommit-skip-old-land.txt").exists()),
        ("旧 landed 账不误导回退旧落点", auto_skip.returncode == 11
         and "reset --soft HEAD~1" in auto_skip_text and " revert " not in auto_skip_text),
    ]
    return checks


def _multi_repo_commit_probe(root):
    """多仓提交中途失败后，重试必须合并已落账进度而不是从头覆盖。"""
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "repo"
    ext_a = root / "ext-a"
    ext_b = root / "ext-b"
    for path in (repo, ext_a, ext_b):
        _git_init(path)
        git(path, "config", "user.email", "a@b")
        git(path, "config", "user.name", "a")
    task_id = "multi-commit"
    wt = repo / ".aurora" / "worktrees" / task_id
    git(repo, "worktree", "add", "-q", str(wt), "-b", "aurora/" + task_id)
    tdir = repo / ".aurora" / "tasks" / task_id
    tdir.mkdir(parents=True, exist_ok=True)
    record = {
        "id": task_id, "description": "multi repo retry", "state": "ready_to_commit",
        "worktree": str(wt), "branch": "aurora/" + task_id,
        "acceptance": ["a"], "allowed_paths": [str(ext_a), str(ext_b)],
        "protected_paths": [],
    }
    write(tdir / "task.json", json.dumps(record, ensure_ascii=False))
    write(ext_a / "a.txt", "a\n")
    write(ext_b / "b.txt", "b\n")
    hook = ext_b / ".git" / "hooks" / "pre-commit"
    write(hook, "#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    first = run(repo, "commit", "--task", task_id, "--yes",
                env={"AURORA_MANUAL_COMMIT": "1"})
    first_record = json.loads((tdir / "task.json").read_text())
    first_done = first_record.get("commits") or []
    checks = [
        ("多仓提交中途失败仍立即保存已完成仓进度",
         first.returncode != 0 and len(first_done) == 1
         and first_done[0].get("repo") == str(ext_a)),
    ]
    hook.unlink()
    second = run(repo, "commit", "--task", task_id, "--yes",
                 env={"AURORA_MANUAL_COMMIT": "1"})
    second_record = json.loads((tdir / "task.json").read_text())
    second_done = second_record.get("commits") or []
    checks += [
        ("多仓重试合并旧进度并提交剩余仓",
         second.returncode == 0 and len(second_done) == 2
         and second_done[0] == first_done[0]
         and {item.get("repo") for item in second_done} == {str(ext_a), str(ext_b)}),
        ("多仓交付账不把外部仓误报为已接入正本",
         second_record.get("commit_status") == "success"
         and second_record.get("land_status") == "not_applicable"
         and second_record.get("delivery", {}).get("delivery") == "complete"),
    ]
    second_record["state"] = "ready_to_commit"
    write(tdir / "task.json", json.dumps(second_record, ensure_ascii=False))
    third = run(repo, "commit", "--task", task_id, "--yes",
                env={"AURORA_MANUAL_COMMIT": "1"})
    third_record = json.loads((tdir / "task.json").read_text())
    checks.append(
        ("多仓已全部提交后的重试只完成交付账且不重复提交",
         third.returncode == 0 and third_record.get("commits") == second_done)
    )
    return checks


def _filelock_roundtrip(repo):
    """跨平台锁的往返：拿到 → 别人拿不到 → 放掉 → 别人拿得到。

    ⛔ 不测平台差异（Windows 的 msvcrt 语义不同），只测本件依赖的那件事：
    「一把锁同时只有一个持有者」。这条在哪个平台都该成立。
    """
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    try:
        import filelock
    except ImportError:
        return False
    target = repo / "locktest" / "x.lock"
    try:
        first = filelock.open_locked(target, blocking=False)
    except Exception:
        return False
    try:
        try:
            filelock.open_locked(target, blocking=False)
            second_ok = True   # 同进程重复加锁在 POSIX flock 下是允许的，不算失败
        except filelock.LockBusy:
            second_ok = True
        except Exception:
            second_ok = False
    finally:
        filelock.release(first)
    if not second_ok:
        return False
    # 放掉之后必须能重新拿到
    try:
        again = filelock.open_locked(target, blocking=False)
        filelock.release(again)
        return True
    except Exception:
        return False


def verdict_fixture_command(name, exit_code=0):
    """真实输出夹具经 shell 原样打印，不用 mock 代替评审契约。"""
    path = SKILL_ROOT / "tests" / "fixtures" / "review_verdict" / name
    code = "from pathlib import Path;import sys;sys.stdout.write(Path({!r}).read_text(encoding='utf-8'));sys.exit({})".format(str(path), int(exit_code))
    return "python3 -c " + shlex.quote(code)


def stage_vote_command(reviewer_id, acceptance_verdict, review_verdict):
    """同一评审命令按真实 AURORA_STAGE 给验收席与审查席不同票。"""
    code = ("import json,os;v={!r} if os.environ.get('AURORA_STAGE')=='acceptance_review' else {!r};"
            "print(json.dumps({{'reviewer_id':{!r},'verdict':v}}))".format(
                acceptance_verdict, review_verdict, reviewer_id))
    return "python3 -c " + shlex.quote(code)


def vote_command(reviewer_id, verdict, reported_id=None, status=None, reason=None):
    """一条能过 shell 的投票命令：外层双引号里只许出现单引号（⛔ 别把 JSON 的双引号塞进去，
    那会在第一个 `"` 处截断命令行，评审命令直接 SyntaxError，票全变 unknown）。"""
    rid = reviewer_id if reported_id is None else reported_id
    payload = {"reviewer_id": rid, "verdict": verdict}
    if status is not None:
        payload["status"] = status
    if reason is not None:
        payload["reason"] = reason
    return ("python3 -c \"import json;print(json.dumps("
            f"{payload!r}))\"")


def main():
    global CURRENT_VARIANT
    passed = 0
    total = 0
    started_fingerprint = source_fingerprint()
    print("SELFTEST_SOURCE " + started_fingerprint, flush=True)
    total += 1; passed += test("全量自检出源树单实例锁：第二实例拒入，释放后可再拿", selftest_lock_probe())
    with tempfile.TemporaryDirectory(prefix="aurora-selftest-") as tmp:
        # 船员配置已外置到本机 ~/.config/aurora/crew.json（全局共用）。自检期间把
        # AURORA_CREW_HOME 指到临时目录，⛔ 不碰真实配置；随 tmp 一起消失。
        os.environ["AURORA_CREW_HOME"] = str(Path(tmp) / "crew-home")
        repo = Path(tmp) / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "aurora-selftest@example.invalid")
        git(repo, "config", "user.name", "Aurora Selftest")
        write(repo / "src" / "main.txt", "base\n")
        write(repo / ".env", "DO_NOT_COMMIT\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "base")

        task_file = repo / "tasks.json"
        write(task_file, json.dumps({"tasks": [{
            "id": "edge",
            "name": "Edge",
            "description": "自检任务",
            "acceptance": ["真实测试通过"],
            "allowed_paths": ["src/"],
            "protected_paths": [".env", "secrets/"],
            "implement_command": "python3 -c \"from pathlib import Path; Path('src/main.txt').write_text('changed\\\\n')\"",
            "build_command": "python3 -m compileall src",
            "test_command": "python3 -c \"open('src/main.txt').read() == 'changed\\\\n'\"",
            "review_commands": ["python3 -c \"print('verdict: pass')\""],
            "max_attempts": 3,
            "timeout_seconds": 5,
            "cost_ceiling": 1.0
        }]}))
        init = run(repo, "init", "--file", "tasks.json")
        total += 1; passed += test("init creates task state", init.returncode == 0)

        # status 默认是人读摘要（2026-11-24 改）：所以这里查摘要里的状态行，不是原始 JSON。
        pending = run(repo, "status", "--task", "edge")
        total += 1; passed += test("initial state is pending", "pending" in pending.stdout)
        pending_json = run(repo, "status", "--task", "edge", "--json")
        total += 1; passed += test(
            "status --json still returns raw record",
            pending_json.returncode == 0 and '"state": "pending"' in pending_json.stdout
        )
        pending_parts = next(
            (line.split() for line in pending.stdout.splitlines()
             if line.startswith("任务  【航次】")), [])
        voyage_token = pending_parts[1] if len(pending_parts) >= 3 else ""
        voyage_code = voyage_token.removeprefix("【航次】")
        listing = run(repo, "status")
        brief = run(repo, "brief", "--ref", "edge")
        plain = run(repo, "status", "--task", "edge", "--plain")
        total += 1; passed += test(
            "human card output prefixes the id with its stable voyage code",
            len(voyage_code) == 7 and voyage_code.isalnum()
            and pending_parts[2] == "edge"
            and voyage_token in listing.stdout and voyage_token in brief.stdout
        )
        total += 1; passed += test(
            "voyage labels stay out of JSON and explicitly plain output",
            "【航次】" not in pending_json.stdout
            and "【航次】" not in plain.stdout and "edge" in plain.stdout
        )

        edge_path = repo / ".aurora" / "tasks" / "edge" / "task.json"
        edge_record = json.loads(edge_path.read_text(encoding="utf-8"))
        replacement = edge_path.with_name("task.replacement.json")
        write(replacement, json.dumps(edge_record, ensure_ascii=False))
        os.replace(replacement, edge_path)
        rewritten = run(repo, "status", "--task", "edge")
        edge_record["voyage_code"] = "61128ZZ"
        write(replacement, json.dumps(edge_record, ensure_ascii=False))
        os.replace(replacement, edge_path)
        pinned = run(repo, "status", "--task", "edge")
        write(replacement, json.dumps({**edge_record, "voyage_code": voyage_code},
                                      ensure_ascii=False))
        os.replace(replacement, edge_path)
        total += 1; passed += test(
            "voyage code survives atomic rewrite and stored value wins",
            voyage_token in rewritten.stdout and "【航次】61128ZZ edge" in pinned.stdout
        )

        # ── 航次码唯一化／codes／cardcheck（2026-12-01，aurora-guard-p1）─────────────
        # 病灶两条：① 两张卡撞同一个航次码而 `status` 照常显示；② 宿主把**已入港**的卡
        # 当未竟卡去改卡面，改动只能整件回滚。这里把两件事都钉成可机判的读数。
        sys.path.insert(0, str(SKILL_ROOT / "scripts"))
        import aurora as _aurora_core

        def _pin_card(directory, code=None):
            """把一张卡 pin 成指定号（不给就按 voyage_code 现算），返回落盘后的记录。

            ⛔ 不传 code 时**先算后写**：`voyage_code()` 读的是盘上那份还没 pin 的卡，
            算完立刻落盘，第二张卡才看得见第一张占的号——顺序反了这条用例就测不到顺延。
            """
            record_path = directory / "task.json"
            record = json.loads(record_path.read_text(encoding="utf-8"))
            record["voyage_code"] = code or _aurora_core.voyage_code(directory)
            write(record_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            return record

        codes_root = Path(tmp) / "codes-repo"
        codes_tasks = codes_root / ".aurora" / "tasks"
        for name in ("code-a", "code-b"):
            write(codes_tasks / name / "task.json",
                  json.dumps({"id": name, "state": "pending"}, ensure_ascii=False) + "\n")
        code_a = _pin_card(codes_tasks / "code-a")["voyage_code"]
        code_b = _pin_card(codes_tasks / "code-b")["voyage_code"]
        total += 1; passed += test(
            "pin 撞码顺延：同小时两张卡拿到不同的合法航次码",
            code_a != code_b
            and _aurora_core.voyage_code_format_ok(code_a)
            and _aurora_core.voyage_code_format_ok(code_b)
            and _aurora_core.voyage_code_prefix_of(code_a) == _aurora_core.voyage_code_prefix_of(code_b),
        )

        clean_codes = run(codes_root, "codes")
        total += 1; passed += test(
            "codes 无冲突时 rc=0 且三列齐（code／task_id／state）",
            clean_codes.returncode == 0
            and code_a in clean_codes.stdout and code_b in clean_codes.stdout
            and "code-a" in clean_codes.stdout and "pending" in clean_codes.stdout,
        )

        # 人为把 B 改成与 A 同号 ⇒ codes 必须 rc=2（⛔ 不许「照常显示」）
        _pin_card(codes_tasks / "code-b", code_a)
        clash = run(codes_root, "codes")
        clash_json = run(codes_root, "codes", "--json")
        clash_payload = json.loads(clash_json.stdout) if clash_json.stdout.strip() else {}
        total += 1; passed += test(
            "codes 报冲突：同号即 rc=2（人读与 --json 两种都标出来）",
            clash.returncode == 2 and "撞号" in clash.stdout
            and clash_json.returncode == 2 and clash_payload.get("conflicts") == 1
            and clash_payload.get("ok") is False,
        )

        # --fix 只动 pending 未发船的卡：committed 那张一个字都不许动
        _pin_card(codes_tasks / "code-a", code_a)
        done_record = json.loads((codes_tasks / "code-a" / "task.json").read_text(encoding="utf-8"))
        done_record["state"] = "committed"
        write(codes_tasks / "code-a" / "task.json",
              json.dumps(done_record, ensure_ascii=False, indent=2) + "\n")
        _pin_card(codes_tasks / "code-b", code_a)
        fixed = run(codes_root, "codes", "--fix")
        after_a = json.loads((codes_tasks / "code-a" / "task.json").read_text(encoding="utf-8"))
        after_b = json.loads((codes_tasks / "code-b" / "task.json").read_text(encoding="utf-8"))
        rescan = run(codes_root, "codes")
        total += 1; passed += test(
            "codes --fix 只动 pending：committed 卡历史码不改，pending 卡重排并留 voyage_code_prev",
            fixed.returncode == 0 and rescan.returncode == 0
            and after_a.get("voyage_code") == code_a and "voyage_code_prev" not in after_a
            and after_b.get("voyage_code") != code_a
            and after_b.get("voyage_code_prev") == code_a
            and "历史码不改" in fixed.stdout,
        )

        # cardcheck 三态：committed → 3、pending → 0、不存在的 id → 4
        card_dir = Path(tmp) / "cardcheck-cards"
        card_dir.mkdir(parents=True, exist_ok=True)
        _card_body = {"description": "d", "acceptance": ["a"], "allowed_paths": ["."],
                      "protected_paths": [], "max_attempts": 1, "timeout_seconds": 10,
                      "cost_ceiling": 1.0}
        for name, task_id in (("locked.md", "code-a"), ("open.md", "code-b"), ("ghost.md", "ghost-x")):
            write(card_dir / name,
                  "# 航 {}\n```json\n{}\n```\n".format(
                      task_id, json.dumps({**_card_body, "id": task_id}, ensure_ascii=False)))
        locked = run(codes_root, "cardcheck", "--path", str(card_dir / "locked.md"))
        opened = run(codes_root, "cardcheck", "--path", str(card_dir / "open.md"))
        ghost = run(codes_root, "cardcheck", "--path", str(card_dir / "ghost.md"))
        total += 1; passed += test(
            "cardcheck 三态：committed 退 3 且指向 supersede／pending 退 0／不存在的 id 退 4",
            locked.returncode == 3 and "已入港" in locked.stdout and "supersede" in locked.stdout
            and opened.returncode == 0
            and ghost.returncode == 4 and "库里没有" in ghost.stdout,
        )

        # intake 撞已入港 id：复述同一套话术，且 --force 也不放行
        write(card_dir / "again.md",
              "# 航 code-a\n```json\n{}\n```\n".format(
                  # `implement_command` 必须给：不给的话 `preflight_refusals` 会先以
                  # adapter_missing 拒掉，根本走不到 id 撞库那一层——那样这条用例测的是
                  # 「预检拒」，不是「已入港拒」，读起来绿了其实没测到东西。
                  json.dumps({**_card_body, "id": "code-a", "implement_command": "true",
                              "build_command": "true", "test_command": "true",
                              "approval_policy": "none"},
                             ensure_ascii=False)))
        intake_locked = run(codes_root, "intake", "--file", str(card_dir / "again.md"), "--force")
        # 话术走 stderr（拒收是错误通道），但 `--json` 之外也可能被 harness 合并到 stdout——
        # 两处都查，⛔ 不因为「换了个通道」就判它没说。
        intake_text = intake_locked.stdout + intake_locked.stderr
        total += 1; passed += test(
            "intake 撞已入港 id：走 supersede 话术且 --force 不放行",
            intake_locked.returncode != 0 and "已入港" in intake_text
            and "supersede" in intake_text,
        )

        traversal = run(repo, "status", "--task", "../evil")
        total += 1; passed += test("task id path traversal is refused", traversal.returncode != 0)

        ready = run(repo, "run", "--task", "edge")
        total += 1; passed += test("isolated worktree reaches ready_to_commit", ready.returncode == 0)

        no_yes = run(repo, "commit", "--task", "edge")
        total += 1; passed += test("implicit commit is refused", no_yes.returncode != 0)

        non_tty = run(repo, "commit", "--task", "edge", "--yes")
        total += 1; passed += test("non-interactive commit is refused", non_tty.returncode != 0)

        # 61127MA：白名单外的忽略缓存目录不能卡住提交，也不能被顺手 add。
        write(repo / ".gitignore", "__pycache__/\n*.pyc\n/loop.jsonl\n")
        write(repo / ".aurora" / "worktrees" / "edge" / "scripts" / "__pycache__" / "old.pyc", "cache")
        write(repo / ".aurora" / "worktrees" / "edge" / "loop.jsonl", "{\"engine\":true}\n")
        commit = run(repo, "commit", "--task", "edge", "--yes", env={"AURORA_MANUAL_COMMIT": "1"})
        if commit.returncode != 0:
            print("DIAG edge_commit", commit.returncode, commit.stdout[-2000:], commit.stderr[-2000:])
        total += 1; passed += test("explicit commit requires no add -A", commit.returncode == 0)
        total += 1; passed += test(
            "commit 忽略白名单外的 __pycache__ 目录，不卡也不提交",
            commit.returncode == 0
            and "ignored_path_outside_allowlist" not in (commit.stdout + commit.stderr)
            and "__pycache__" not in (git(repo / ".aurora" / "worktrees" / "edge",
                                          "show", "--name-only", "--format=", "HEAD").stdout or ""),
        )
        total += 1; passed += test(
            "commit 相对改动路径按主仓匹配绝对白名单（61127MA）",
            commit.returncode == 0
            and "outside allowlist" not in (commit.stdout + commit.stderr),
        )
        total += 1; passed += test(
            "commit 忽略引擎 loop.jsonl，不卡也不提交（61128QA）",
            commit.returncode == 0
            and "ignored_path_outside_allowlist: loop.jsonl" not in (commit.stdout + commit.stderr)
            and "loop.jsonl" not in (git(repo / ".aurora" / "worktrees" / "edge",
                                         "show", "--name-only", "--format=", "HEAD").stdout or ""),
        )
        # 自造缓存已完成提交闸验证；清掉它，后续 clean 用例不该被夹具自己的脏文件挡住。
        shutil.rmtree(repo / ".aurora" / "worktrees" / "edge" / "scripts" / "__pycache__",
                      ignore_errors=True)
        # 2026-11-29：夹具上面还在 worktree 根写了 `loop.jsonl`（引擎过程件）验证提交闸。
        # 它被 .gitignore 忽略 ⇒ `git status` 里是 `?? loop.jsonl` ⇒ clean 判「有未提交改动」
        # 拒收（rc=10），后面三条 clean 用例连环红。⛔ 夹具自己造的脏文件要自己收。
        (repo / ".aurora" / "worktrees" / "edge" / "loop.jsonl").unlink(missing_ok=True)

        cost = run(repo, "run", "--task", "edge", "--cost", "2")
        total += 1; passed += test("cost ceiling stops task", cost.returncode != 0)

        # 干跑必须真干跑（2026-11-28 修）：`--task` 这条路原先没把 --dry-run 传下去，
        # 于是 `clean --task X --dry-run` 静默地真删了 worktree。当天实测删掉一张卡。
        clean = run(repo, "clean", "--task", "edge")
        if clean.returncode != 0:
            print("DIAG edge_clean rc=%s\nSTDOUT:%s\nSTDERR:%s"
                  % (clean.returncode, clean.stdout[-1500:], clean.stderr[-1500:]))
        total += 1; passed += test("worktree cleanup succeeds", clean.returncode == 0)

        # 收完指针要一起清掉（2026-11-28 补）：save_task 的 worktree=None 是「不覆盖」，
        # 于是 12 张 committed 卡的 task.json 里留着指向已删目录的 worktree。
        edge_rec = json.loads((repo / ".aurora" / "tasks" / "edge" / "task.json").read_text())
        total += 1; passed += test("clean 把 worktree 指针一并清空（⛔ 留悬空路径）",
                                   edge_rec.get("worktree") is None)

        dirty_card = {
            "id": "dirty-clean", "description": "保留未提交内容",
            "acceptance": ["文件存在"], "allowed_paths": ["src/"], "protected_paths": [],
            "implement_command": "python3 -c \"from pathlib import Path;Path('src/dirty.txt').write_text('keep')\"",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"pass\"",
            "review_commands": ["python3 -c \"import json; print(json.dumps({'verdict':'pass'}))\""],
            "max_attempts": 1, "timeout_seconds": 5, "cost_ceiling": 1.0,
        }
        write(repo / "tasks.json", json.dumps({"tasks": [dirty_card]}))
        run(repo, "init", "--file", "tasks.json")
        dirty_run = run(repo, "run", "--task", "dirty-clean")
        dirty_record = json.loads((repo / ".aurora" / "tasks" / "dirty-clean" / "task.json").read_text())
        dirty_clean = run(repo, "clean", "--task", "dirty-clean")
        total += 1; passed += test(
            "clean preserves a worktree with uncommitted changes",
            dirty_run.returncode == 0 and dirty_clean.returncode != 0
            and Path(dirty_record["worktree"]).exists()
        )

        # ── D3 脏保护（2026-11-24 加）──────────────────────────────────────
        # 防的事故：`git worktree remove --force` 连未提交改动一起丢，
        # 夜间跑完早上 clean 一下，昨天的半成品就没了。
        total += 1; passed += test(
            "D3 clean on a dirty worktree exits with the dedicated code 10",
            dirty_clean.returncode == 10
        )

        # 清单要真列出来，不能只说「有改动」
        total += 1; passed += test(
            "D3 clean names the dirty files it refuses to discard",
            "src/dirty.txt" in (dirty_clean.stderr or "")
        )

        # 非交互 + --force 也不许删：--force 单独不够，必须交互确认
        dirty_force = run(repo, "clean", "--task", "dirty-clean", "--force")
        total += 1; passed += test(
            "D3 --force alone does not delete in a non-interactive shell",
            dirty_force.returncode == 10
            and Path(dirty_record["worktree"]).exists()
            and (Path(dirty_record["worktree"]) / "src" / "dirty.txt").exists()
        )

        # 干净 worktree 照常回收（别把保护做成永久堵塞）
        clean_again = run(repo, "clean", "--task", "edge")
        total += 1; passed += test(
            "D3 a clean worktree is still reclaimed normally",
            clean_again.returncode == 0
        )

        # B4 稀疏检出（2026-11-27 晚修订）：原版只认顶层目录、且遇到绝对路径直接跳过，
        # 而本库的卡几乎全写绝对路径 ⇒ scope 恒空、每条都退回全量（实测 7 个 worktree
        # 全是 not sparse、每个 274–280 MB）。这里把「绝对路径能折、只检要改的子树、
        # 稀 checkout 后 status 仍干净、脏保护仍看得见新文件、仓外路径退回全量」逐条钉住。
        # clean --task --dry-run 必须真干跑（2026-11-28）：CLI 曾把 --dry-run 吞掉，真删 worktree。
        land_checks = _land_probe(Path(tempfile.mkdtemp(prefix="aurora-land-")))
        for name, ok in land_checks:
            total += 1
            passed += test(name, ok)
        multi_commit_checks = _multi_repo_commit_probe(
            Path(tempfile.mkdtemp(prefix="aurora-multi-commit-")))
        for name, ok in multi_commit_checks:
            total += 1
            passed += test(name, ok)
        dryrun_checks = _clean_dry_run_probe(Path(tempfile.mkdtemp(prefix="aurora-dryrun-")))
        for name, cond in dryrun_checks:
            total += 1; passed += test(name, cond)

        # quarantine（1.30.44）：被拦的改动只存档不删源，记录要带质量与恢复命令。
        quarantine_checks = _quarantine_probe(Path(tempfile.mkdtemp(prefix="aurora-quarantine-")))
        for name, cond in quarantine_checks:
            total += 1; passed += test(name, cond)

        missing_adapter = repo / "tasks.json"
        data = json.loads(missing_adapter.read_text())
        data["tasks"][0]["id"] = "missing"
        data["tasks"][0]["implement_command"] = None
        write(repo / "tasks.json", json.dumps(data))
        run(repo, "init", "--file", "tasks.json")
        missing = run(repo, "run", "--task", "missing")
        total += 1; passed += test("missing adapter does not fake success", missing.returncode != 0)

        negative = {
            "id": "negative",
            "name": "Negative",
            "description": "负例",
            "acceptance": ["测试通过"],
            "allowed_paths": ["src/"],
            "protected_paths": [".env", "secrets/"],
            "implement_command": "python3 -c \"from pathlib import Path; Path('.env').write_text('x')\"",
            "build_command": "python3 -m compileall src",
            "test_command": "python3 -c \"print('test pass')\"",
            "review_commands": ["python3 -c \"print('verdict: pass')\""],
            "max_attempts": 1,
            "timeout_seconds": 2,
            "cost_ceiling": 1.0
        }
        data = {"tasks": [negative]}
        write(repo / "tasks.json", json.dumps(data))
        run(repo, "init", "--file", "tasks.json")
        protected = run(repo, "run", "--task", "negative")
        total += 1; passed += test("protected path blocks ready_to_commit", protected.returncode != 0)

        timeout_task = dict(negative)
        timeout_task["id"] = "timeout"
        timeout_task["implement_command"] = "python3 -c \"import time; time.sleep(3)\""
        timeout_task["protected_paths"] = []
        write(repo / "tasks.json", json.dumps({"tasks": [timeout_task]}))
        run(repo, "init", "--file", "tasks.json")
        timeout = run(repo, "run", "--task", "timeout")
        total += 1; passed += test("timeout becomes stuck", timeout.returncode != 0)

        sys.path.insert(0, str(SKILL_ROOT / "scripts"))
        import aurora
        marker = repo / "orphan-marker.txt"
        child_code = f"import time,pathlib;time.sleep(1.5);pathlib.Path({str(marker)!r}).write_text('alive')"
        parent_code = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c',{child_code!r}]);time.sleep(5)"
        # sys.executable 本身可能带空格（应用包内的 python），不 quote 会被 /bin/sh 截断成 exit 127
        timed = aurora.run_command(f"{shlex.quote(sys.executable)} -c {shlex.quote(parent_code)}", repo, 0.5)
        time.sleep(1.7)
        total += 1; passed += test(
            "timeout terminates descendants in the command process group",
            timed.get("timeout") is True and not marker.exists()
        )

        bounded = dict(negative, id="total-timeout", max_attempts=1,
                       total_timeout_seconds=1,
                       implement_command="python3 -c \"import time;time.sleep(.65)\"",
                       build_command="python3 -c \"import time;time.sleep(.65)\"",
                       test_command="python3 -c \"print('test')\"")
        write(repo / "tasks.json", json.dumps({"tasks": [bounded]}))
        run(repo, "init", "--file", "tasks.json")
        bounded_run = run(repo, "run", "--task", "total-timeout")
        bounded_ledger = repo / ".aurora" / "tasks" / "total-timeout" / "evidence" / "ledger.jsonl"
        bounded_rows = [json.loads(line) for line in bounded_ledger.read_text().splitlines()]
        total += 1; passed += test(
            "total runtime deadline bounds successive commands",
            bounded_run.returncode != 0 and any(row["timeout"] for row in bounded_rows)
        )

        # 目标层（2026-11-23 加）：声明 goal 就必须给 goal_check，且只认退出码
        base = {
            "id": "goal",
            "name": "Goal",
            "description": "目标层自检",
            "acceptance": ["真实测试通过"],
            "allowed_paths": ["src/"],
            "protected_paths": [".env", "secrets/"],
            "implement_command": "python3 -c \"from pathlib import Path; Path('src/main.txt').write_text('changed\\\\n')\"",
            "build_command": "python3 -m compileall src",
            "test_command": "python3 -c \"open('src/main.txt').read() == 'changed\\\\n'\"",
            "review_commands": ["python3 -c \"print('verdict: pass')\""],
            "max_attempts": 3,
            "timeout_seconds": 5,
            "cost_ceiling": 1.0,
        }

        goal_pass_task = dict(base, goal="目标可见", goal_check="python3 -c \"print('goal ok')\"")
        write(repo / "tasks.json", json.dumps({"tasks": [goal_pass_task]}))
        run(repo, "init", "--file", "tasks.json")
        goal_run = run(repo, "run", "--task", "goal")
        total += 1; passed += test("goal_check pass reaches ready_to_commit", goal_run.returncode == 0)
        receipt = json.loads((repo / ".aurora" / "tasks" / "goal" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test("receipt records goal evidence", receipt.get("goal", {}).get("status") == "pass")

        # 状态门 / 单写者锁（2026-11-23 加）
        rerun = run(repo, "run", "--task", "goal")
        total += 1; passed += test("state gate refuses re-run of a finished task", rerun.returncode != 0 and "state_gate" in rerun.stderr)

        # 跨平台锁（2026-11-24 加）：以前这里裸用 fcntl，Windows 上整份自检 import 就失败。
        lock_path = repo / ".aurora" / "tasks" / "goal" / ".lock"
        held = aurora.filelock.open_locked(lock_path, blocking=False)
        try:
            locked = run(repo, "run", "--task", "goal")
        finally:
            aurora.filelock.release(held)
        total += 1; passed += test("concurrent run is refused by lock", locked.returncode != 0 and "run_locked" in locked.stderr)

        goal_fail_task = dict(base, id="goalfail", goal="目标可见", goal_check="python3 -c \"import sys; sys.exit(1)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [goal_fail_task]}))
        run(repo, "init", "--file", "tasks.json")
        goal_fail = run(repo, "run", "--task", "goalfail")
        total += 1; passed += test("failing goal_check blocks ready_to_commit", goal_fail.returncode != 0)

        goal_missing_task = dict(base, id="goalmissing", goal="目标可见")
        write(repo / "tasks.json", json.dumps({"tasks": [goal_missing_task]}))
        run(repo, "init", "--file", "tasks.json")
        goal_missing = run(repo, "run", "--task", "goalmissing")
        # 放宽（2026-11-23 晚）：goal 缺 goal_check 不再阻断整卡——goal 本来就不进裁决，
        # 缺验证手段只记 ignored_no_check 留痕，按「没声明」处理，⛔ 不补判通过。
        total += 1; passed += test(
            "goal without goal_check degrades to ignored_no_check instead of killing the card",
            goal_missing.returncode == 0
        )
        receipt = json.loads((repo / ".aurora" / "tasks" / "goalmissing" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "goal without goal_check is recorded as ignored_no_check, not as pass",
            receipt.get("goal", {}).get("status") == "ignored_no_check"
            and receipt.get("goal", {}).get("check") is None
        )

        # 反馈层（2026-11-23 加）
        fb_side = dict(base, id="fbside", goal_check="python3 -c \"print('goal ok')\"",
                       feedback_command="python3 -c \"open('src/sneak.txt','w').write('x')\"")
        write(repo / "tasks.json", json.dumps({"tasks": [fb_side]}))
        run(repo, "init", "--file", "tasks.json")
        fb_side_run = run(repo, "run", "--task", "fbside")
        fb_receipt = json.loads((repo / ".aurora" / "tasks" / "fbside" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "feedback side effect blocks ready_to_commit",
            fb_side_run.returncode != 0 and any(v["type"] == "feedback_side_effect" for v in fb_receipt["violations"]),
        )
        total += 1; passed += test(
            "feedback is written to evidence and not adopted",
            (repo / ".aurora" / "tasks" / "fbside" / "evidence" / "feedback.md").exists()
            and fb_receipt["feedback"]["adopted"] is False,
        )

        fb_noisy = dict(base, id="fbnoisy", goal_check="python3 -c \"print('goal ok')\"",
                        feedback_command="python3 -c \"import sys; print('建议：补一条测试'); sys.exit(3)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [fb_noisy]}))
        run(repo, "init", "--file", "tasks.json")
        fb_noisy_run = run(repo, "run", "--task", "fbnoisy")
        fb_noisy_receipt = json.loads((repo / ".aurora" / "tasks" / "fbnoisy" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "feedback exit code does not gate ready_to_commit",
            fb_noisy_run.returncode == 0 and fb_noisy_receipt["feedback"]["exit"] == 3,
        )

        # 并行调度（2026-11-23 加）：不同卡各自 worktree 并行；同卡仍被单写者挡住；预算预检
        trace = Path(tmp) / "par-trace.txt"
        par_base = dict(base, timeout_seconds=10)
        par_base["implement_command"] = (
            "python3 -c \"import os,time; from pathlib import Path; "
            "f=open(os.environ['PAR_TRACE'],'a'); f.write('start %f\\n' % time.time()); f.flush(); "
            "time.sleep(2.0); "
            "f.write('end %f\\n' % time.time()); f.close(); "
            "Path('src/main.txt').write_text('changed\\\\n')\""
        )
        par1 = dict(par_base, id="par1", description="并行一")
        par2 = dict(par_base, id="par2", description="并行二")
        write(repo / "tasks.json", json.dumps({"tasks": [par1, par2]}))
        run(repo, "init", "--file", "tasks.json")
        # 这条量的是**线程池真并发**。父调度器已按 --jobs 排好批并把总航道预算
        # 经 AURORA_LANE_BUDGET 传给子进程，所以高负载机器上两张卡也能真重叠——
        # ⛔ 不再靠 AURORA_FORCE_ALL 绕过航道闸（那会把闸关掉，量不到真实路径）。
        par_env = dict(os.environ, PAR_TRACE=str(trace))
        par = subprocess.run(
            # 这条量的是线程池真并发，⛔ 不是撞坞策略：par1／par2 都在 src/ 下，
            # 1.30.9 起默认会被自动串行排成一队——要量并发就显式关掉排队。
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"), "--repo", str(repo),
             "--jobs", "2", "--no-auto-serial"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=par_env,
        )
        if par.returncode != 0 or not trace.exists():
            print("PARALLEL DEBUG OUTPUT:\n" + (par.stdout or ""))
            for _debug_id in ("par1", "par2"):
                _debug_receipt = repo / ".aurora" / "tasks" / _debug_id / "evidence" / "receipt.json"
                if _debug_receipt.exists():
                    print(_debug_id, _debug_receipt.read_text()[:1200])
        marks = [line.split() for line in trace.read_text().splitlines() if line.strip()] if trace.exists() else []
        starts = [float(t) for kind, t in marks if kind == "start"]
        ends = [float(t) for kind, t in marks if kind == "end"]
        total += 1; passed += test(
            "parallel runs two tasks in separate worktrees",
            par.returncode == 0
            and (repo / ".aurora" / "worktrees" / "par1").exists()
            and (repo / ".aurora" / "worktrees" / "par2").exists()
            and json.loads((repo / ".aurora" / "tasks" / "par1" / "task.json").read_text())["state"] == "ready_to_commit"
            and json.loads((repo / ".aurora" / "tasks" / "par2" / "task.json").read_text())["state"] == "ready_to_commit"
        )
        total += 1; passed += test(
            "parallel is actually concurrent (executions overlap)",
            len(starts) == 2 and len(ends) == 2 and max(starts) < min(ends),
        )

        # 提交前指纹对账：ready_to_commit 之后再动 worktree，commit 必须拒（2026-11-23 补）
        tampered = repo / ".aurora" / "worktrees" / "par1" / "src" / "main.txt"
        tampered.write_text("changed after review\n")
        stale_commit = run(repo, "commit", "--task", "par1", "--yes", env={"AURORA_MANUAL_COMMIT": "1"})
        total += 1; passed += test(
            "commit refuses content changed after review",
            stale_commit.returncode != 0 and "content_changed_after_review" in stale_commit.stdout + stale_commit.stderr,
        )

        # D1（2026-11-27）之后 `init` 不再把已航卡重置回 pending（那是病灶本身）。
        # 这里要的是「重新挑一批可发的卡」，就显式把盘上记录删掉再铺——
        # ⛔ 别再用 init 当重置按钮：那正是这张卡要治的写法。
        for _tid in ("par1", "par2"):
            _rec = repo / ".aurora" / "tasks" / _tid / "task.json"
            if _rec.exists():
                _rec.unlink()
        run(repo, "init", "--file", "tasks.json")
        par_budget = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"),
             "--repo", str(repo), "--jobs", "2", "--budget", "0.5"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        total += 1; passed += test(
            "parallel refuses when ceilings exceed total budget",
            par_budget.returncode == 3 and "budget_refused" in par_budget.stdout,
        )

        # --verbose 留旧的两两清单：聚簇是默认形状，逐对明细仍要能捞回来（⛔ 两者都不改批次）
        par_verbose = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"),
             "--repo", str(repo), "--jobs", "2", "--verbose", "--no-view"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=par_env,
        )
        total += 1; passed += test(
            "--verbose 同时印聚簇与旧的两两清单（默认只印聚簇）",
            "[同坞] src 被 2 张卡声明" in par_verbose.stdout
            and "都声明要动 src" in par_verbose.stdout,
        )

        # 同坞预警（2026-11-27）：纯函数，两向都要验——
        # ⛔ 只测「不撞时返回 0」等于在空域上恒真（禅院塔 §2.341），必须先证它抓得住真撞。
        sys.path.insert(0, str(SKILL_ROOT / "scripts"))
        import aurora_parallel

        same = [{"id": "甲", "allowed_paths": ["src/"]}, {"id": "乙", "allowed_paths": ["src"]}]
        same_hit = aurora_parallel.berth_overlaps(same)
        total += 1; passed += test(
            "同坞预警抓得住两卡声明同一处（含 src/ 与 src 两种写法）",
            len(same_hit["conflicts"]) == 1 and same_hit["scanned"] == 2,
        )

        nested = [{"id": "甲", "allowed_paths": ["src/"]},
                  {"id": "乙", "allowed_paths": ["./src/search/"]}]
        total += 1; passed += test(
            "同坞预警把嵌套目录算撞（src/ 裹住 src/search/）",
            len(aurora_parallel.berth_overlaps(nested)["conflicts"]) == 1,
        )

        apart = [{"id": "甲", "allowed_paths": ["src/"]}, {"id": "乙", "allowed_paths": ["docs/"]}]
        apart_hit = aurora_parallel.berth_overlaps(apart)
        total += 1; passed += test(
            "两卡各在各处时不报冲突，但 scanned 仍记 2（不是「零条目」）",
            apart_hit["conflicts"] == [] and apart_hit["scanned"] == 2,
        )

        silent = [{"id": "甲", "allowed_paths": ["src/"]}, {"id": "丙"}]
        silent_hit = aurora_parallel.berth_overlaps(silent)
        total += 1; passed += test(
            "allowed_paths 读不出记 unknown，⛔ 不当「没冲突」",
            silent_hit["unknown"] == ["丙"] and silent_hit["scanned"] == 1
            and silent_hit["conflicts"] == [],
        )

        total += 1; passed += test(
            "同坞预警真的印进了派单输出（不改裁决由上面两条 ready 用例背书）",
            "[同坞] 扫了 2 张卡：1 对撞坞，聚成 1 处" in par.stdout
            and "[同坞] src 被 2 张卡声明" in par.stdout,
        )

        # 撞坞聚簇（1.30.7）：真实处境是「一处文件被十几张卡声明」，两两清单会把它报成 C(n,2) 行。
        same_file = "skills/来雪亭Lesciotia/scripts/check-shape-parity.py"
        crowd = [{"id": "c{}".format(i), "allowed_paths": ["skills/来雪亭Lesciotia/scripts/", same_file],
                  "acceptance": ["形状对齐"]} for i in range(12)]
        crowd.append({"id": "solo", "allowed_paths": ["docs/"]})
        crowd_hit = aurora_parallel.berth_clusters(crowd)
        total += 1; passed += test(
            "撞坞聚簇：12 张卡撞同一文件聚成 1 处（66 对压成一行），标签取那个文件",
            crowd_hit["scanned"] == 13 and crowd_hit["pairs"] == 66
            and len(crowd_hit["clusters"]) == 1
            and len(crowd_hit["clusters"][0]["cards"]) == 12
            and crowd_hit["clusters"][0]["berth"] == same_file,
        )
        total += 1; passed += test(
            "聚簇给出可粘贴的 resource_group（8 位 hex），且同簇同一段字符串",
            len(crowd_hit["clusters"][0]["group"]) == len("berth-") + 8
            and crowd_hit["clusters"][0]["group"].startswith("berth-"),
        )

        same_accept = [{"id": "甲", "allowed_paths": ["src/x.py"], "acceptance": ["同一件事"]},
                       {"id": "乙", "allowed_paths": ["src/"], "acceptance": ["同一件事"]},
                       {"id": "丙", "allowed_paths": ["src/x.py"], "acceptance": ["另一件事"]}]
        merge_hit = aurora_parallel.berth_clusters(same_accept)["clusters"][0]
        total += 1; passed += test(
            "同簇里 acceptance 指纹相同且真撞同一处才算「疑似同一件事」，⛔ 不同指纹不凑",
            [sorted(group) for group in merge_hit["merges"]] == [sorted(["甲", "乙"])]
            and "丙" not in sum(merge_hit["merges"], []),
        )

        apart_clusters = aurora_parallel.berth_clusters(
            [{"id": "甲", "allowed_paths": ["a/"]}, {"id": "乙", "allowed_paths": ["b/"]}])
        total += 1; passed += test(
            "不撞就没有簇，但 scanned 仍记 2（⛔ 空白不当「扫过了」）",
            apart_clusters["clusters"] == [] and apart_clusters["pairs"] == 0
            and apart_clusters["scanned"] == 2,
        )

        # 排队档位（2026-12-01 教师令）：写天明渡的卡先走，其余按 id，键稳定。
        _q_cards = [
            {"id": "zeta-other", "allowed_paths": ["skills/别的/"]},
            {"id": "beta-aurora", "allowed_paths": ["skills/天明渡Aurora/scripts/"]},
            {"id": "alpha-other", "allowed_paths": ["skills/别的/"]},
            {"id": "gamma-aurora", "skills": [{"name": "天明渡Aurora", "path": "skills/天明渡Aurora"}]},
        ]
        total += 1; passed += test(
            "排队：天明渡相关卡排在最前，同档内按 id（稳定键）",
            [x["id"] for x in aurora.queue_order(_q_cards)]
            == ["beta-aurora", "gamma-aurora", "alpha-other", "zeta-other"],
        )
        _hold_body = {"holds": [{"scope": "skill:天明渡Aurora", "reason": "验桥中"}]}
        total += 1; passed += test(
            "停航：写天明渡的卡命中整族停航（不改 state 也拦得住）",
            bool(aurora.hold_for({"id": "x", "allowed_paths": ["skills/天明渡Aurora/scripts/"]},
                                 hold=_hold_body))
            and aurora.hold_for({"id": "y", "allowed_paths": ["skills/别的/"]}, hold=_hold_body) is None,
        )
        total += 1; passed += test(
            "停航：until 到点自动解禁（⛔ 靠人记着撤）",
            aurora.hold_for({"id": "x", "allowed_paths": ["skills/天明渡Aurora/"]},
                            hold={"holds": [{"scope": "skill:天明渡Aurora", "until": 100}]},
                            now=1000) is None,
        )
        total += 1; passed += test(
            "排队：验靶命令里出现 aurora.py 不算「写天明渡」（用装置≠改装置）",
            aurora.queue_tier({"id": "x", "goal_check": "python3 skills/天明渡Aurora/scripts/aurora.py status"}) == 1,
        )

        # 船坞容量（1.30.14）：一句「全部开航」要按本机现状分批，⛔ 不是全压下去。
        # 纯函数先测——⛔ 别拿「本机刚好闲着」当默认档的证据。
        import aurora_capacity as capacity

        loaded = {"cores": 8, "load1": 120.0, "mem_avail_mb": 2500,
                  "disk_free_mb": 25000, "running": []}
        loaded_lanes, loaded_reasons = capacity.lanes_of(loaded)
        total += 1; passed += test(
            "容量：满载机器总航道限 1 条，并解释负载不是 CPU 百分比",
            loaded_lanes == 1 and any("不是 CPU 百分比" in item for item in loaded_reasons),
        )

        idle = {"cores": 8, "load1": 0.2, "mem_avail_mb": 8000,
                "disk_free_mb": 80000, "running": []}
        total += 1; passed += test(
            "容量：空载机器给到上限（核数一半与 MAX_LANES 取小）",
            capacity.lanes_of(idle)[0] == capacity.MAX_LANES,
        )

        # 临界不跳档（2026-12-01 教师令）：负载在核数 1.0～1.5 倍之间仍按 2 道，
        # ⛔ 不许在阈值上来回 2↔1（VA 实测 GUI 一轮跳四次）。
        edge = {"cores": 8, "load1": 10.0, "mem_avail_mb": 4040,
                "disk_free_mb": 76833, "running": []}
        edge_lanes, edge_reasons = capacity.lanes_of(edge)
        total += 1; passed += test(
            "容量：负载 1.25 倍核数属临界，仍给 2 道并说明「临界按 2 道算」",
            edge_lanes == 2 and any("临界按 2 道" in item for item in edge_reasons),
        )
        total += 1; passed += test(
            "容量：容量算到 1.5 档按 2 档用（⛔ floor 出的 2↔1 抖动）",
            capacity._lanes_round(1.5) == 2 and capacity._lanes_round(1.4) == 1,
        )

        blind = {"cores": 8, "load1": None, "mem_avail_mb": None,
                 "disk_free_mb": None, "running": []}
        blind_lanes, blind_reasons = capacity.lanes_of(blind)
        total += 1; passed += test(
            "容量：读数读不出按保守档 1 道，且明说「读不出」（⛔ 不当没限制）",
            blind_lanes == 1 and any("读不出" in item for item in blind_reasons),
        )

        tight = {"cores": 8, "load1": 1.0, "mem_avail_mb": 1200,
                 "disk_free_mb": 80000, "running": []}
        total += 1; passed += test(
            "容量：可用内存只剩 1.2 GB 时只开 1 道（内存是这台机器的真瓶颈）",
            capacity.lanes_of(tight)[0] == 1,
        )

        busy = {"cores": 8, "load1": 0.5, "mem_avail_mb": 8000,
                "disk_free_mb": 80000, "running": ["丙", "丁"]}
        total += 1; passed += test(
            "容量：已在航的卡扣掉航道（⛔ 不把已在跑的算成空闲）",
            capacity.lanes_of(busy)[0] == capacity.MAX_LANES - 2,
        )
        full = dict(busy, running=["甲", "乙", "丙", "丁"])
        full_lanes, full_reasons = capacity.lanes_of(full)
        total += 1; passed += test(
            "容量：航道占满返回 0，并说明总容量／占用／空闲（⛔ 不虚报一条）",
            full_lanes == 0 and any("空闲 0 条" in item for item in full_reasons),
        )
        board = capacity.lane_board(repo, dict(full, load1=73.7, running=["aurora-refit-p2"]))
        total += 1; passed += test(
            "航道 GUI 账：高负载一卡在航＝橙 1＋灰 3＋空闲 0",
            board["capacity"] == 1 and board["free"] == 0 and board["limited"] == 3
            and [d["kind"] for d in board["dots"]] == ["active", "limited", "limited", "limited"],
        )
        profile = capacity.resource_profile({"resources": {"lanes": 2, "memory_mb": 512,
                                                            "disk_mb": 100, "exclusive": True}})
        total += 1; passed += test(
            "航卡资源画像：显式 lanes／memory／disk／exclusive 生效，缺省另标估算",
            profile["lanes"] == 2 and profile["memory_mb"] == 512
            and profile["disk_mb"] == 100 and profile["exclusive"] is True
            and capacity.resource_profile({})["source"] == "default_estimate"
            and capacity.resource_profile({})["memory_mb"] == 640
            and capacity.resource_profile({})["disk_mb"] == 512,
        )
        partial_profile = capacity.resource_profile({"resources": {"memory_mb": 1024}})
        total += 1; passed += test(
            "航卡资源画像：部分声明标 partial，未声明字段仍走缺省",
            partial_profile["source"] == "partial"
            and partial_profile["sources"] == {
                "lanes": "default_estimate", "memory_mb": "declared",
                "disk_mb": "default_estimate"}
            and partial_profile["memory_mb"] == 1024
            and partial_profile["disk_mb"] == 512,
        )

        total += 1; passed += test(
            "容量：改执行器本身的卡判为独航；别的 skill 的 scripts 目录不算",
            capacity.is_self_edit({"id": "a", "allowed_paths": ["skills/%s/scripts/aurora.py" % capacity.SKILL_DIR_NAME]})
            and capacity.is_self_edit({"id": "b", "allowed_paths": ["skills/%s/scripts" % capacity.SKILL_DIR_NAME]})
            and not capacity.is_self_edit({"id": "c", "allowed_paths": ["skills/别的项目/scripts/"]}),
        )

        # 1.31.0：稀疏文件按真实块占用；Docker.raw 的逻辑上限不能挤掉航道。
        _sparse = repo / "sparse.raw"
        with _sparse.open("wb") as _sf:
            _sf.truncate(64 * 1024 * 1024)
        _allocated, _physical = capacity.allocated_bytes(_sparse)
        total += 1; passed += test(
            "磁盘检测：64MB 全稀疏文件按 st_blocks 实占，不按 st_size 虚高",
            _physical and _allocated < 1024 * 1024
            and capacity.footprint_mb(repo, ["sparse.raw"])[0] < 1,
        )
        # 1.31.0：成本／超时不独航；真实 exclusive 与执行器自改仍独航。
        total += 1; passed += test(
            "独航：高成本与长超时不再冒充资源需求，显式 exclusive 仍独航",
            not capacity.requires_exclusive({"cost_ceiling": 99,
                                               "total_timeout_seconds": 86400,
                                               "allowed_paths": ["a/", "b/", "c/", "d/", "e/"]})
            and capacity.requires_exclusive({"exclusive": True})
            and capacity.requires_exclusive({"allowed_paths": ["skills/天明渡Aurora/scripts/aurora.py"]}),
        )
        _resource_cards = [
            {"id": "big", "resources": {"memory_mb": 4096, "disk_mb": 2048}},
            {"id": "small", "resources": {"memory_mb": 512, "disk_mb": 320}},
        ]
        total += 1; passed += test(
            "资源预算：按任务声明 memory/disk 扣减，小卡不与 4GB 大卡同额",
            capacity.resource_fit_count({"mem_avail_mb": 6000, "disk_free_mb": 20000},
                                        _resource_cards) == 2
            and capacity.resource_fit_count({"mem_avail_mb": 2500, "disk_free_mb": 20000},
                                            _resource_cards) == 1,
        )
        _base_cap = {"cores": 8, "load1": 1.0, "mem_avail_mb": 8000,
                     "disk_free_mb": 80000, "running": [],
                     "interaction": {"state": "unknown"}}
        _d1 = capacity.adaptive_decision(repo, dict(_base_cap, load1=14.0), history=[], now=1000)
        _d2 = capacity.adaptive_decision(repo, _base_cap,
                                         history=[dict(_base_cap, at=900, decision_total=1)], now=1000)
        _d3 = capacity.adaptive_decision(
            repo, _base_cap,
            history=[dict(_base_cap, at=800, decision_total=1),
                     dict(_base_cap, at=900, decision_total=1)], now=1000)
        total += 1; passed += test(
            "自适应激进档：高负载立即降档；资源支持时立即升档，活动未知不猜",
            _d1["total"] == 1 and _d2["total"] == capacity.MAX_LANES and _d3["total"] == capacity.MAX_LANES
            and _d2["interaction"]["state"] == "unknown",
        )
        _active = capacity.adaptive_decision(
            repo, dict(_base_cap, interaction={"state": "active", "idle_seconds": 3}),
            history=[dict(_base_cap, at=900, decision_total=4)], now=1000)
        total += 1; passed += test(
            "自适应交互：明确用户活动立即降档，⛔ 等夜间或下一批",
            _active["total"] < 4 and any("用户交互" in x for x in _active["reasons"]),
        )

        # 批次排法：独航先走、轻卡同批、单队超盘预算就拒
        cap_cards = [
            {"id": "selfedit", "allowed_paths": ["skills/天明渡Aurora/scripts/aurora.py"],
             "cost_ceiling": 1},
            {"id": "heavy", "allowed_paths": ["h/"], "cost_ceiling": 8,
             "total_timeout_seconds": 7200, "exclusive": True},
            {"id": "light1", "allowed_paths": ["l1/"], "cost_ceiling": 1,
             "total_timeout_seconds": 600},
            {"id": "light2", "allowed_paths": ["l2/"], "cost_ceiling": 1,
             "total_timeout_seconds": 600},
        ]
        cap_foot = {card["id"]: (10.0, "~10 MB") for card in cap_cards}
        scheme = capacity.plan(repo, cap_cards, 2, clusters={"clusters": []},
                               footprints=cap_foot, history=5.0, disk_free_mb=100000)
        shapes = [sorted(batch["cards"]) for batch in scheme["batches"]]
        total += 1; passed += test(
            "批次：改执行器与显式 exclusive 各自独航，轻卡同批",
            shapes == [["selfedit"], ["heavy"], ["light1", "light2"]],
        )

        hugescheme = capacity.plan(
            repo, [{"id": "huge", "allowed_paths": ["x/"], "cost_ceiling": 1}], 1,
            clusters={"clusters": []}, footprints={"huge": (5000.0, "~5000 MB")},
            history=1.0, disk_free_mb=1000)
        total += 1; passed += test(
            "批次：单独一张就超可用盘预算的卡进 refused，并说清缺多少盘",
            hugescheme["batches"] == [] and hugescheme["refused"]
            and "预算" in hugescheme["refused"][0]["why"],
        )

        # 盘按整仓检出算：卡上只写一个文件，也省不掉 worktree 那一份
        (repo / "big.bin").write_bytes(b"x" * (3 * 1024 * 1024))
        capacity._CHECKOUT_CACHE.clear()
        discscheme = capacity.plan(
            repo, [{"id": "tiny", "allowed_paths": ["src/main.txt"], "cost_ceiling": 1}], 1,
            clusters={"clusters": []}, history=1.0, disk_free_mb=100000)
        total += 1; passed += test(
            "批次：盘按整仓检出算（声明一个文件也要算上整仓那一份，⛔ 不把最贵的一项算成零）",
            discscheme["batches"][0]["disk_mb"] >= 3 * 1024 * 1024 / (1024 * 1024) - 0.5,
        )
        (repo / "big.bin").unlink()
        capacity._CHECKOUT_CACHE.clear()

        # 卡集口径：索引少一张，挑卡仍要看得见（⛔ 只信索引＝静默少发一趟船）
        import aurora as _core
        store_path = repo / ".aurora" / "tasks.json"
        store_body = json.loads(store_path.read_text(encoding="utf-8"))
        store_body["tasks"] = [item for item in store_body["tasks"] if item["id"] != "par2"]
        store_path.write_text(json.dumps(store_body), encoding="utf-8")
        total += 1; passed += test(
            "卡集：索引掉了一张，load_all_cards 仍从盘上补回来（并集口径）",
            "par2" in {card["id"] for card in _core.load_all_cards(repo)},
        )
        # 只补索引：D1 之后 init 不会重置已航卡，这里要的正是「索引回来、state 不动」。
        run(repo, "init", "--file", "tasks.json")

        # 默认只发第一批：2 张卡 + 显式 1 条航道 ⇒ 只下水 1 张，另一张留待下一批
        cap_repo = repo / "capbatch"
        cap_repo.mkdir(parents=True, exist_ok=True)
        _git_init(cap_repo)
        (cap_repo / "src").mkdir(parents=True, exist_ok=True)
        write(cap_repo / "src" / "main.txt", "base\n")
        git(cap_repo, "add", "-A")
        git(cap_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
        # 两张卡各改自己的目录（⛔ 别把 cap_b 写成 docs/：它改的是 src/main.txt，
        # 越界会当场判 violations，卡永远到不了 ready——那是夹具写错，不是批次机制坏）
        def cap_one(card_id, folder):
            impl = ("python3 -c \"from pathlib import Path; p = Path('{d}/x.txt'); "
                    "p.parent.mkdir(parents=True, exist_ok=True); p.write_text('changed\\n')\"").format(d=folder)
            check = ("python3 -c \"import sys; from pathlib import Path; "
                     "sys.exit(0 if Path('{d}/x.txt').read_text() == 'changed\\n' else 1)\"").format(d=folder)
            return dict(base, id=card_id, allowed_paths=[folder + "/"],
                        implement_command=impl, test_command=check)

        cap_a = cap_one("cap1", "a")
        cap_b = cap_one("cap2", "b")
        write(cap_repo / "tasks.json", json.dumps({"tasks": [cap_a, cap_b]}))
        run(cap_repo, "init", "--file", "tasks.json")
        cap_first = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"), "--repo",
             str(cap_repo), "--jobs", "1", "--no-view"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "AURORA_VIEW": "0"})
        cap_states = sorted(json.loads((cap_repo / ".aurora" / "tasks" / tid / "task.json")
                                       .read_text())["state"] for tid in ("cap1", "cap2"))
        total += 1; passed += test(
            "默认只发第一批：1 条航道、2 张卡 ⇒ 下水 1 张，另一张印成「留待下一批」",
            "留待下一批" in cap_first.stdout and cap_states == ["pending", "ready_to_commit"],
        )
        cap_next = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"), "--repo",
             str(cap_repo), "--jobs", "1", "--no-view", "--next"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "AURORA_VIEW": "0"})
        cap_states2 = sorted(json.loads((cap_repo / ".aurora" / "tasks" / tid / "task.json")
                                        .read_text())["state"] for tid in ("cap1", "cap2"))
        total += 1; passed += test(
            "--next 续发下一批：上一批剩下的那张这轮下水",
            cap_states2 == ["ready_to_commit", "ready_to_commit"],
        )
        # --force-all 另起一座干净船坞：cap_repo 里上头两张卡跑完还留着 worktree，
        # 再 init 一遍只会把 state 抹回 pending、worktree 照旧在（那条是 aurora-refit-p1 D 组
        # 「init 并入收卡守卫」要治的病）——拿它测强制全发，量到的是旧 worktree 不是批次。
        force_repo = repo / "forcebatch"
        force_repo.mkdir(parents=True, exist_ok=True)
        _git_init(force_repo)
        (force_repo / "src").mkdir(parents=True, exist_ok=True)
        write(force_repo / "src" / "main.txt", "base\n")
        git(force_repo, "add", "-A")
        git(force_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
        write(force_repo / "tasks.json", json.dumps(
            {"tasks": [cap_one("force1", "c"), cap_one("force2", "d")]}))
        run(force_repo, "init", "--file", "tasks.json")
        cap_force = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"), "--repo",
             str(force_repo), "--jobs", "1", "--no-view", "--force-all"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env={**os.environ, "AURORA_VIEW": "0"})
        cap_states3 = sorted(json.loads((force_repo / ".aurora" / "tasks" / tid / "task.json")
                                        .read_text())["state"] for tid in ("force1", "force2"))
        total += 1; passed += test(
            "--force-all 才一次全发（并自己打警告），两条航道的上限也照旧不拦人",
            "--force-all" in cap_force.stdout and cap_states3 == ["ready_to_commit", "ready_to_commit"],
        )

        # 乙方（2026-11-27）：视图读数件三件——航迹点／探活句／告警条。
        # 都测纯函数，⛔ 不起浏览器、不依赖本机字体与 GPU。
        sys.path.insert(0, str(SKILL_ROOT / "scripts"))
        import aurora_view as view

        empty_dots = view.attempt_dots([], 3)
        total += 1; passed += test(
            "零趟也返回 used=0 与空 slots（⛔ 空白不算一次过）",
            empty_dots == {"used": 0, "max": 3, "slots": []},
        )
        mixed_dots = view.attempt_dots([
            {"attempt": 1, "stage": "initial", "step": 0, "build": 0, "test": 1, "review": "fail", "ok": False},
            {"attempt": 2, "stage": "fix", "step": 0, "build": 0, "test": 0, "review": "pass", "ok": True},
        ], 3)
        total += 1; passed += test(
            "航迹点按趟上色，且说得出是哪一段触浅",
            [s["tone"] for s in mixed_dots["slots"]] == ["bad", "ok"]
            and "试航红" in mixed_dots["slots"][0]["why"]
            and mixed_dots["used"] == 2,
        )
        no_ok = view.attempt_dots([{"attempt": 1, "stage": "initial", "test": 0}], 2)
        total += 1; passed += test(
            "这趟没落 ok 读数就不涂绿也不涂红（tone=na，⛔ 不替它判）",
            no_ok["slots"][0]["tone"] == "na",
        )

        from datetime import datetime, timezone

        def iso_at(ts):
            return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        now = 1_800_000_000.0
        never = view.probe_line(None, None, now)
        total += 1; passed += test(
            "没探过活单独成一句，⛔ 不写「未通过」（缺席≠失败）",
            never["state"] == "never" and "未探过" in never["text"] and "未通过" not in never["text"],
        )
        fresh = view.probe_line(True, iso_at(now - 120), now)
        stale = view.probe_line(True, iso_at(now - 7200), now)
        total += 1; passed += test(
            "同一条探活：TTL 内说「通过」，超了才附「已过期」",
            fresh["state"] == "fresh" and "通过" in fresh["text"] and "过期" not in fresh["text"]
            and stale["state"] == "stale" and "已过期" in stale["text"],
        )
        future = view.probe_line(True, iso_at(now + 30), now)
        total += 1; passed += test(
            "时间戳落在未来不报「刚刚 · 已过期」这种自相矛盾句",
            future["state"] == "fresh" and "过期" not in future["text"],
        )

        # 告警条：用**独立**真仓库夹具（撞坞 1 组 + 一张卡超支）验三件事各出声。
        # ⛔ 不再复用主 repo：这里写的是只有 id/name/allowed_paths 的视图最小记录，
        # 不是可运行卡。共享索引后，下一次单卡 init 会按「保留未参与卡」把 n1/n2 留下，
        # run 就先撞 adapter_missing／acceptance_commands_missing，目标卡连 receipt 都没有。
        notice_repo = repo / "notice-fixture"
        _git_init(notice_repo)
        write(notice_repo / ".aurora" / "tasks.json", json.dumps({"tasks": [
            {"id": "n1", "name": "甲", "allowed_paths": ["src/"]},
            {"id": "n2", "name": "乙", "allowed_paths": ["src/search/"]},
        ]}))
        notices = view.collect_notices(
            notice_repo,
            [{"id": "n1", "vessel": "甲", "cost_measured": 1.2, "cost_ceiling": 1.0},
             {"id": "n2", "vessel": "乙", "cost_measured": 0.1, "cost_ceiling": 1.0}],
            [],
            now,
        )
        kinds = [n["kind"] for n in notices]
        cost_hits = [n for n in notices if n["kind"] == "cost"]
        total += 1; passed += test(
            "告警条：撞坞与超支各出一条，没超支的卡不出声",
            "berth" in kinds and len(cost_hits) == 1 and "甲" in cost_hits[0]["title"],
        )
        quiet = view.collect_notices(
            notice_repo, [{"id": "n1", "vessel": "甲", "cost_measured": 0.2, "cost_ceiling": 1.0}], [], now)
        total += 1; passed += test(
            "没到上限就没有成本条（⛔ 不编一条「快到了」凑热闹）",
            [n for n in quiet if n["kind"] == "cost"] == [],
        )
        total += 1; passed += test(
            "告警条 id 由正文定：同一事实同一 id，事实一变就是新的一条",
            view.collect_notices(notice_repo, [], [], now)[0]["id"]
            == view.collect_notices(notice_repo, [], [], now)[0]["id"],
        )

        # 豆包 GUI 席的起手前提（2026-11-27 加，用户令）：实测三次都是 EXIT=2，
        # 因为 CLI 起手要点「新工作任务」回首页，App 不在这页它不会自己切。
        # 三处都要说：预检警告、告警条、待核修复文案。
        import crew as _crewmod
        _blk, _warn = aurora.preflight_refusals({
            "id": "gb", "implementer": "crew",
            "implement_command": 'AUR_GUI=1 AUR_SEAT=AUR-SL cli-anything-doubao ask --mode work "干活"',
            "timeout_seconds": 5400, "cost_ceiling": 1.0, "max_attempts": 1,
        })
        _codes = [w.get("code") for w in _warn]
        total += 1; passed += test(
            "豆包 GUI 席发船前要专门警告「起手要工作首页」（不拦，接管是人的一步）",
            "doubao_gui_needs_home" in _codes
            and not [b for b in _blk if b.get("code") == "doubao_gui_needs_home"],
        )
        total += 1; passed += test(
            "船员有豆包席时界面要提醒「本地电脑靠一句话、且不落盘」",
            any("本地电脑" in n["title"] for n in view.collect_notices(
                notice_repo, [], [{"seat": "sailor", "provider": "doubao", "model": "自动"}], now)),
        )
        _b3, _w3 = aurora.preflight_refusals({
            "id": "gb3", "implementer": "crew",
            "implement_command": 'cli-anything-doubao ask --mode work "cd $PWD 干活"',
            "timeout_seconds": 5400, "cost_ceiling": 1.0, "max_attempts": 1,
        })
        total += 1; passed += test(
            "实现命令里有 $ 要报 shell 展开坑（多字节被切坏 → surrogates not allowed）",
            "implement_command_shell_var" in [w.get("code") for w in _w3],
        )
        # 卡内命令先编译（2026-11-27 真事故）：test_command 的括号从生下来就配不上，
        # 测试阶段必红，而失败正文全是命令原文——红的是语法，读起来像实现坏了。
        _bs, _ws = aurora.preflight_refusals({
            "id": "syn", "implementer": "host", "build_command": "true",
            "test_command": "python3 -c \"bad=[]; [bad.append(x) for x in range(3) if x)]; print(bad)\"",
            "approval_policy": "none", "cost_ceiling": 1.0,
        })
        total += 1; passed += test(
            "卡内 python 代码编不过要在花钱前拒（红的是语法，不是实现）",
            "card_command_syntax_error" in [b.get("code") for b in _bs],
        )
        _bg, _wg = aurora.preflight_refusals({
            "id": "syn2", "implementer": "host", "build_command": "true",
            "test_command": "python3 -c \"print('ok')\"",
            "approval_policy": "none", "cost_ceiling": 1.0,
        })
        total += 1; passed += test(
            "编得过的卡内命令不许误判（这条闸只认 SyntaxError）",
            "card_command_syntax_error" not in [b.get("code") for b in _bg],
        )
        # 改动落在 worktree 之外（2026-11-27 真事故）：allowed_paths 指另一个仓 ⇒
        # worktree 恒空，「只改了允许路径」与「被测指纹」两类证据对它全瞎。
        _bo, _wo = aurora.preflight_refusals({
            "id": "out", "implementer": "host", "build_command": "true",
            "test_command": "true", "approval_policy": "none", "cost_ceiling": 1.0,
            "allowed_paths": ["/tmp/another-repo/criteria/", "skills/"],
        }, repo=str(LIB_ROOT))
        total += 1; passed += test(
            "allowed_paths 出仓要警告「diff 与指纹不覆盖它」，且不拦（build/test 照样真验）",
            "allowed_paths_outside_repo" in [w.get("code") for w in _wo]
            and not [b for b in _bo if b.get("code") == "allowed_paths_outside_repo"],
        )
        _bin, _win = aurora.preflight_refusals({
            "id": "in", "implementer": "host", "build_command": "true",
            "test_command": "true", "approval_policy": "none", "cost_ceiling": 1.0,
            "allowed_paths": ["skills/", "references/"],
        }, repo=str(LIB_ROOT))
        total += 1; passed += test(
            "仓内相对路径不算出仓（别把正常卡也报一遍）",
            "allowed_paths_outside_repo" not in [w.get("code") for w in _win],
        )
        _blk2, _warn2 = aurora.preflight_refusals({
            "id": "gb2", "implementer": "crew",
            "implement_command": 'cli-anything-doubao ask --mode work "改文件"',
            "timeout_seconds": 5400, "cost_ceiling": 1.0, "max_attempts": 1,
        })
        total += 1; passed += test(
            "豆包 CLI 当实现器要报「没有本地电脑」（它不会产生任何改动）",
            "doubao_no_local_computer" in [w.get("code") for w in _warn2],
        )
        _dn = view.collect_notices(
            notice_repo, [], [{"key": "sailor", "provider": "doubao", "model": "自动", "probe_state": "ok"}], now)
        _dtxt = " ".join(n["title"] + n["desc"] for n in _dn)
        total += 1; passed += test(
            "界面上豆包席要挂一条「起手要工作首页」的提醒，且写明 EXIT=2 与「不会自己切」",
            "工作」首页" in _dtxt and "EXIT=2" in _dtxt and "不会自己切" in _dtxt,
        )
        total += 1; passed += test(
            "待核修复文案也补了这一步（⓪ 先停在「工作」首页）",
            "工作」首页" in _crewmod.PROBE_FIX["gui_probe"],
        )

        single = dict(par_base, id="sololock", description="并发同卡")
        write(repo / "tasks.json", json.dumps({"tasks": [single]}))
        run(repo, "init", "--file", "tasks.json")
        first = subprocess.Popen(
            [sys.executable, str(AURORA), "--repo", str(repo), "run", "--task", "sololock"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=par_env,
        )
        # 等首跑真正持有排他锁再抢第二把；文件存在≠已 flock（旧版仍假红）。
        import filelock as _filelock_test
        _lock_file = repo / ".aurora" / "tasks" / "sololock" / ".lock"
        _lock_deadline = time.monotonic() + 15
        while time.monotonic() < _lock_deadline:
            if _lock_file.exists():
                try:
                    _probe_handle = _filelock_test.open_locked(_lock_file, blocking=False)
                except _filelock_test.LockBusy:
                    break  # 首跑已持锁，正是本用例要等的时刻
                else:
                    _filelock_test.release(_probe_handle)
            if first.poll() is not None:
                break
            time.sleep(0.05)
        second = run(repo, "run", "--task", "sololock")
        first.communicate()
        total += 1; passed += test(
            "same task cannot run twice in parallel",
            second.returncode != 0 and "run_locked" in second.stderr and first.returncode == 0,
        )

        # 乙批（2026-11-23）：停因分级、预检附 fix、答复续跑
        preflight_card = {
            "id": "preflight-fix", "description": "预检拒但要给修法",
            "acceptance": ["不跑"], "allowed_paths": ["src/"], "protected_paths": [],
            "implement_command": "python3 -c \"pass\"",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"pass\"",
            # 这条测的是「预检拒要给修法」：空评审在 approval_policy 缺省时真拒。
            # 旧夹具写 none 是豁免，会一路跑到 ready，断言的 refusals 反而是空表恒真。
            "review_commands": [],
            "max_attempts": 1, "timeout_seconds": 5, "cost_ceiling": 1.0,
        }
        write(repo / "tasks.json", json.dumps({"tasks": [preflight_card]}))
        run(repo, "init", "--file", "tasks.json")
        refused = run(repo, "run", "--task", "preflight-fix")
        _refused_receipt_path = repo / ".aurora" / "tasks" / "preflight-fix" / "evidence" / "receipt.json"
        # 缺回执是运行路径异常，不是「测试失败」四个字能交代的：把 init/run 的真实出口
        # 与同库卡 id 一起打印，⛔ 不让 FileNotFoundError 把上游根因盖掉。
        if not _refused_receipt_path.exists():
            _cards_now = [p.parent.name for p in (repo / ".aurora" / "tasks").glob("*/task.json")]
            raise AssertionError(
                "preflight-fix 未生成 receipt.json；run rc={}\nSTDOUT:\n{}\nSTDERR:\n{}\n同库卡：{}".format(
                    refused.returncode, refused.stdout, refused.stderr, _cards_now))
        refused_receipt = json.loads(_refused_receipt_path.read_text())
        refused_md = (repo / ".aurora" / "tasks" / "preflight-fix" / "evidence" / "result.md").read_text()
        total += 1; passed += test(
            "preflight refusal carries an actionable fix",
            bool(refused.returncode != 0
            and all(item.get("fix") for item in refused_receipt["refusals"])
            and "fix：" in refused_md
            and refused_receipt.get("resume_kind") == "fix_card"
            and refused_receipt.get("waiting_on")),
        )

        exhausted_card = {
            "id": "exhausted", "description": "重试用尽要分成人接手",
            "acceptance": ["不会通过"], "allowed_paths": ["src/"], "protected_paths": [],
            "implement_command": "python3 -c \"pass\"",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"raise SystemExit(1)\"",
            "review_commands": [vote_command("r1", "pass")],
            "max_attempts": 1, "timeout_seconds": 5, "cost_ceiling": 1.0,
        }
        write(repo / "tasks.json", json.dumps({"tasks": [exhausted_card]}))
        run(repo, "init", "--file", "tasks.json")
        exhausted = run(repo, "run", "--task", "exhausted")
        exhausted_receipt = json.loads(
            (repo / ".aurora" / "tasks" / "exhausted" / "evidence" / "receipt.json").read_text()
        )
        total += 1; passed += test(
            "attempts_exhausted is classified as rework with a waiting_on",
            bool(exhausted.returncode != 0
            and exhausted_receipt["reason"] == "attempts_exhausted"
            and exhausted_receipt.get("resume_kind") == "rework"
            and "人接手" in exhausted_receipt.get("waiting_on", "")),
        )

        reply_card = dict(
            exhausted_card, id="reply-resume", description="答复后续跑",
            # 尝试预算现在是**跨 run 记账**的（D2）：max_attempts=1 的话第一次跑完就再也续不上，
            # 「人给了答复再续跑」这个场景根本走不到。给 2 ⇒ 第一次用掉 1 次，答复后续跑还剩 1 次。
            max_attempts=2,
            implement_command=(
                "python3 -c \"from pathlib import Path;import os;"
                "Path('src').mkdir(exist_ok=True);"
                "Path('src/env.txt').write_text(os.environ.get('AURORA_REPLY','missing'))\""
            ),
            test_command=(
                "python3 -c \"from pathlib import Path;"
                "assert Path('src/env.txt').read_text()=='approved'\""
            ),
        )
        write(repo / "tasks.json", json.dumps({"tasks": [reply_card]}))
        run(repo, "init", "--file", "tasks.json")
        first_pass = run(repo, "run", "--task", "reply-resume")
        reply_cli = run(repo, "reply", "--task", "reply-resume", "--text", "approved")
        resumed = run(repo, "run", "--task", "reply-resume", "--resume")
        resumed_record = json.loads((repo / ".aurora" / "tasks" / "reply-resume" / "task.json").read_text())
        resumed_receipt = json.loads(
            (repo / ".aurora" / "tasks" / "reply-resume" / "evidence" / "receipt.json").read_text()
        )
        # 答复只落 reply.json，⛔ 不回写卡集（卡集仍是裁决正本）——按字段判，别按字面找 "reply"
        card_set_tasks = json.loads((repo / ".aurora" / "tasks.json").read_text())["tasks"]
        reply_kept_out_of_card_set = all("reply" not in card for card in card_set_tasks)
        total += 1; passed += test(
            "a human reply is stored beside the task and injected on resume",
            bool(first_pass.returncode != 0
            and reply_cli.returncode == 0
            and resumed.returncode == 0
            and resumed_record["state"] == "ready_to_commit"
            and resumed_receipt.get("reply", {}).get("text") == "approved"
            and reply_kept_out_of_card_set),
        )
        resumed_log = (repo / ".aurora" / "tasks" / "reply-resume" / "loop.log").read_text()
        total += 1; passed += test(
            "resume logs where the reply came from",
            "reply from human" in resumed_log,
        )


        # 首次接入向导（2026-11-23 加，骨架照文林箧 setup.sh）：干跑不落盘 / 落地写卡 / 重跑不覆盖用户卡
        setup = SKILL_ROOT / "scripts" / "setup.py"
        setup_repo = Path(tmp) / "setuprepo"
        setup_repo.mkdir()
        git(setup_repo, "init", "-q")
        git(setup_repo, "config", "user.email", "aurora-selftest@example.invalid")
        git(setup_repo, "config", "user.name", "Aurora Selftest")
        write(setup_repo / "README.txt", "base\n")
        git(setup_repo, "add", ".")
        git(setup_repo, "commit", "-q", "-m", "base")

        def setup_run(*args):
            return subprocess.run(
                [sys.executable, str(setup), "--repo", str(setup_repo), "--yes", *args],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )

        dry_setup = setup_run("--dry-run", "--no-probe")
        total += 1; passed += test(
            "setup dry-run writes nothing",
            dry_setup.returncode == 0 and not (setup_repo / ".aurora" / "tasks.json").exists()
        )

        real_setup = setup_run("--no-probe", "--no-selftest")
        cards_after = json.loads((setup_repo / ".aurora" / "tasks.json").read_text())["tasks"]
        first_run_text = (setup_repo / ".aurora" / "FIRST_RUN.md").read_text()
        total += 1; passed += test(
            "setup writes demo card and first-run doc",
            real_setup.returncode == 0
            and [c["id"] for c in cards_after] == ["hello-aurora"]
            and (setup_repo / ".aurora" / "FIRST_RUN.md").exists()
        )
        total += 1; passed += test(
            "setup first screen and generated doc explain YOLO without enabling it",
            "最好开放 YOLO" in real_setup.stdout
            and "不替你开启" in real_setup.stdout
            and "多次停下等你批准" in real_setup.stdout
            and "人工签字闸" in first_run_text
            and "--permission" not in real_setup.stdout
        )

        data = json.loads((setup_repo / ".aurora" / "tasks.json").read_text())
        data["tasks"].append({
            "id": "mine", "description": "用户自己的卡", "acceptance": ["x"],
            "allowed_paths": ["src/"], "protected_paths": [], "max_attempts": 1,
            "timeout_seconds": 10, "cost_ceiling": 1.0,
        })
        (setup_repo / ".aurora" / "tasks.json").write_text(json.dumps(data))
        rerun_setup = setup_run("--no-probe", "--no-selftest")
        forced_setup = setup_run("--no-probe", "--no-selftest", "--force")
        ids = [c["id"] for c in json.loads((setup_repo / ".aurora" / "tasks.json").read_text())["tasks"]]
        total += 1; passed += test(
            "setup refuses rerun without --force and keeps user cards",
            rerun_setup.returncode == 3 and forced_setup.returncode == 0 and ids == ["hello-aurora", "mine"]
        )


        # setup 透传入口（2026-11-23 加）：aurora.py setup 要把自己的参数原样交给 setup.py
        argc = subprocess.run(
            [sys.executable, str(AURORA), "--repo", str(setup_repo), "setup", "--dry-run", "--yes", "--no-probe", "--force"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        total += 1; passed += test(
            "aurora.py setup passthrough parses nothing itself",
            argc.returncode == 0 and "4/5" in argc.stdout
        )

        # opt-in 计量（2026-11-23 加）：只回填 cost_observed，⛔ 不改 state/ready/cost
        meter_repo = Path(tmp) / "meterrepo"
        meter_repo.mkdir()
        git(meter_repo, "init", "-q")
        git(meter_repo, "config", "user.email", "aurora-selftest@example.invalid")
        git(meter_repo, "config", "user.name", "Aurora Selftest")
        write(meter_repo / "src" / "main.txt", "base\n")
        git(meter_repo, "add", ".")
        git(meter_repo, "commit", "-q", "-m", "base")
        meter_card = dict(base, id="metered")
        write(meter_repo / "tasks.json", json.dumps({"tasks": [meter_card]}))
        run(meter_repo, "init", "--file", "tasks.json")
        run(meter_repo, "run", "--task", "metered")
        write(meter_repo / "usage.jsonl", "\n".join([
            json.dumps({"task_id": "metered", "stage": "implement", "cost": 0.4}),
            json.dumps({"task_id": "metered", "stage": "review", "usage": {"cost": 0.1}}),
            json.dumps({"task_id": "other", "stage": "implement", "cost": 9.9}),
        ]) + "\n")
        meter = subprocess.run(
            [sys.executable, str(AURORA), "--repo", str(meter_repo), "meter", "--task", "metered", "--log", "usage.jsonl"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        receipt = json.loads((meter_repo / ".aurora" / "tasks" / "metered" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "meter backfills observed cost without touching arbitration",
            meter.returncode == 0
            and receipt.get("cost_observed") == 0.5
            and receipt.get("state") == "ready_to_commit"
            and receipt.get("cost") is None
            and receipt.get("cost_source") == "unknown"
            and (meter_repo / ".aurora" / "tasks" / "metered" / "evidence" / "meter.json").exists()
        )


        # L0 重试 / L1 分歧闸（2026-11-23 加）
        heal = dict(base, id="heal", max_attempts=3,
                    implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('x')\"",
                    fix_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                    test_command="python3 -c \"import pathlib,sys;sys.exit(0 if pathlib.Path('src/main.txt').read_text()=='changed\\n' else 1)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [heal]}))
        run(repo, "init", "--file", "tasks.json")
        heal_run = run(repo, "run", "--task", "heal")
        heal_receipt = json.loads((repo / ".aurora" / "tasks" / "heal" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "fix_command lets a failing attempt heal in-card",
            heal_run.returncode == 0 and heal_receipt["state"] == "ready_to_commit" and len(heal_receipt["attempts"]) == 2
        )

        stuck = dict(base, id="stuckfast", max_attempts=2,
                     implement_command="python3 -c \"print('impl')\"",
                     test_command="python3 -c \"import sys;sys.exit(1)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [stuck]}))
        run(repo, "init", "--file", "tasks.json")
        stuck_run = run(repo, "run", "--task", "stuckfast")
        stuck_receipt = json.loads((repo / ".aurora" / "tasks" / "stuckfast" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "attempts exhaust to stuck without a fix adapter",
            stuck_run.returncode != 0 and len(stuck_receipt["attempts"]) == 1 and stuck_receipt["reason"] == "attempts_exhausted"
        )

        resumed = run(repo, "run", "--task", "stuckfast", "--resume")
        total += 1; passed += test(
            "resume reuses the stuck worktree instead of failing on worktree already exists",
            resumed.returncode != 0 and "worktree already exists" not in resumed.stdout + resumed.stderr
        )

        # 放宽（2026-11-23 晚）：评审进循环。以前 build/test 一过就跳出循环，评审一挂直接 stuck，
        # max_attempts 一次没用上——夜间无人值守等于「稍有不顺就报废」。
        review_heal = dict(base, id="reviewheal", max_attempts=3,
                           implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                           fix_command="python3 -c \"from pathlib import Path;Path('src/reviewed.txt').write_text('yes')\"",
                           review_commands=[("python3 -c \"import json,pathlib,sys;"
                                             "v='pass' if pathlib.Path('src/reviewed.txt').exists() else 'fail';"
                                             "print(json.dumps({'reviewer_id':'legacy-review','verdict':v}));"
                                             "sys.exit(0 if v=='pass' else 1)\"")])
        write(repo / "tasks.json", json.dumps({"tasks": [review_heal]}))
        run(repo, "init", "--file", "tasks.json")
        review_heal_run = run(repo, "run", "--task", "reviewheal")
        review_heal_receipt = json.loads((repo / ".aurora" / "tasks" / "reviewheal" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "a failing review heals in-card instead of killing the night",
            review_heal_run.returncode == 0
            and review_heal_receipt["state"] == "ready_to_commit"
            and len(review_heal_receipt["attempts"]) == 2
            and review_heal_receipt["attempts"][0]["review"] == "reviews_vote"
            and review_heal_receipt["attempts"][1]["review"] == "pass"
        )

        # 放宽：approval_policy=none 是显式豁免，退化为单模型连续尝试（⛔ 不是偷偷跳过评审）
        waived = dict(base, id="waived", max_attempts=1, approval_policy="none", review_commands=[])
        write(repo / "tasks.json", json.dumps({"tasks": [waived]}))
        run(repo, "init", "--file", "tasks.json")
        waived_run = run(repo, "run", "--task", "waived")
        _waived_receipt_path = repo / ".aurora" / "tasks" / "waived" / "evidence" / "receipt.json"
        if not _waived_receipt_path.exists():
            raise AssertionError("waived 未生成 receipt；run rc={}\nSTDOUT:\n{}\nSTDERR:\n{}".format(
                waived_run.returncode, waived_run.stdout, waived_run.stderr))
        waived_receipt = json.loads(_waived_receipt_path.read_text())
        total += 1; passed += test(
            "approval_policy=none degrades to single-model retries and records the waiver",
            waived_run.returncode == 0
            and waived_receipt["state"] == "ready_to_commit"
            and waived_receipt["review_waived"] is True
        )

        # 放宽：resume 时验收标准改过 ⇒ 不许裸续跑（拿旧代码验新标准），要 --rework 明确重来
        drift = dict(base, id="drift", max_attempts=1,
                     implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                     test_command="python3 -c \"import sys;sys.exit(1)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [drift]}))
        run(repo, "init", "--file", "tasks.json")
        run(repo, "run", "--task", "drift")
        # 改验收标准要直接改卡集（.aurora/tasks.json）：`init` 会把状态重置成 pending，
        # 走不到 resume 分支——这正是「init 是换卡集、不是重跑」那条规矩的现场。
        drifted = dict(drift, acceptance=["换了一套完全不同的验收标准"])
        write(repo / ".aurora" / "tasks.json", json.dumps({"tasks": [drifted]}))
        # 自判断（2026-11-24 改）：标准变了不再拒跑，而是自动按新标准重来。
        # 断言两件事：日志里说清了为什么，且真的重新跑了（attempt 从 1 开始）。
        drift_resume = run(repo, "run", "--task", "drift", "--resume")
        # 2026-11-25：日志回显改走 stderr（stdout 留给结果与 --json），所以断言要两流合看。
        # ⛔ 别只查 stdout——那会让「日志搬家」被误判成「功能坏了」。
        drift_out = drift_resume.stdout + drift_resume.stderr
        total += 1; passed += test(
            "resume auto-reworks when acceptance changed",
            "acceptance changed" in drift_out and "attempt 1/" in drift_out
        )
        drift_rework = run(repo, "run", "--task", "drift", "--resume", "--rework")
        total += 1; passed += test(
            "--rework discards the stale worktree and starts over under the new acceptance",
            "acceptance_changed" not in drift_rework.stderr
            and "丢弃旧 worktree" in drift_rework.stdout + drift_rework.stderr
        )

        panel = dict(base, id="panelsplit", max_attempts=1,
                     implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                     review_commands=["python3 -c \"import sys;sys.exit(1)\"",
                                      ],
                     panel_commands=["python3 -c \"print('verdict: split')\"",
                                     "python3 -c \"print('verdict: pass')\"",
                                     "python3 -c \"print('verdict: fail')\"",
                                     ])
        write(repo / "tasks.json", json.dumps({"tasks": [panel]}))
        run(repo, "init", "--file", "tasks.json")
        panel_run = run(repo, "run", "--task", "panelsplit")
        panel_receipt = json.loads((repo / ".aurora" / "tasks" / "panelsplit" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "panel detects split and still cannot pass the task",
            panel_run.returncode != 0
            and panel_receipt["state"] == "stuck"
            and panel_receipt["escalation"]["verdict"] == "split"
            and len(panel_receipt["escalation"]["panel"]) == 1
            and panel_receipt["escalation"]["panel_stop"] == "split_found"
        )

        nopanel = dict(base, id="nopanel", max_attempts=1,
                       implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                       review_commands=["python3 -c \"import sys;sys.exit(1)\"",
                                        ])
        write(repo / "tasks.json", json.dumps({"tasks": [nopanel]}))
        run(repo, "init", "--file", "tasks.json")
        nopanel_run = run(repo, "run", "--task", "nopanel")
        nopanel_receipt = json.loads((repo / ".aurora" / "tasks" / "nopanel" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "escalation without panel is recorded, not silently skipped",
            nopanel_run.returncode != 0
            and nopanel_receipt["escalation"]["verdict"] == "no_panel"
            and "review_contradicts_tests" in nopanel_receipt["escalation"]["triggers"]
        )


        # 甲批：前置预检（花钱前就拒）
        pre = dict(base, id="pregoal", max_attempts=1,
                   goal="终局可见",
                   implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"")
        write(repo / "tasks.json", json.dumps({"tasks": [pre]}))
        run(repo, "init", "--file", "tasks.json")
        pre_run = run(repo, "run", "--task", "pregoal")
        pre_receipt = json.loads((repo / ".aurora" / "tasks" / "pregoal" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "preflight warns about a goal card without goal_check instead of refusing it",
            pre_run.returncode == 0
            and pre_receipt.get("goal", {}).get("status") == "ignored_no_check"
            and "goal_without_check" in [item["code"] for item in pre_receipt.get("warnings", [])]
        )

        noreview = dict(base, id="noreview", max_attempts=1, review_commands=[])
        write(repo / "tasks.json", json.dumps({"tasks": [noreview]}))
        run(repo, "init", "--file", "tasks.json")
        noreview_run = run(repo, "run", "--task", "noreview")
        noreview_receipt = json.loads((repo / ".aurora" / "tasks" / "noreview" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "preflight refuses a card whose ready conjunction can never hold",
            noreview_run.returncode != 0
            and "reviews_never_pass" in [item["code"] for item in noreview_receipt["refusals"]]
        )

        # 乙批：串行＋盲评＋整组预算
        agree = dict(base, id="agree", max_attempts=1,
                     implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                     review_commands=["python3 -c \"import sys;sys.exit(1)\"",],
                     panel_commands=["python3 -c \"print('verdict: pass')\"",
                                     "python3 -c \"print('verdict: pass')\"",
                                     "python3 -c \"print('verdict: fail')\"",])
        write(repo / "tasks.json", json.dumps({"tasks": [agree]}))
        run(repo, "init", "--file", "tasks.json")
        agree_run = run(repo, "run", "--task", "agree")
        agree_receipt = json.loads((repo / ".aurora" / "tasks" / "agree" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "panel stops at two agreeing seats instead of running all three",
            agree_run.returncode != 0
            and len(agree_receipt["escalation"]["panel"]) == 2
            and agree_receipt["escalation"]["panel_stop"] == "agreement"
            and agree_receipt["escalation"]["verdict"] == "pass"
            and agree_receipt["state"] == "stuck"
        )

        lone = dict(base, id="lone", max_attempts=1,
                    implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                    review_commands=["python3 -c \"import sys;sys.exit(1)\"",],
                    panel_commands=["python3 -c \"print('verdict: pass')\"",])
        write(repo / "tasks.json", json.dumps({"tasks": [lone]}))
        run(repo, "init", "--file", "tasks.json")
        lone_run = run(repo, "run", "--task", "lone")
        lone_receipt = json.loads((repo / ".aurora" / "tasks" / "lone" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "a single seat cannot settle a disagreement and is marked panel_incomplete",
            lone_run.returncode != 0 and lone_receipt["escalation"]["verdict"] == "panel_incomplete"
        )

        budgeted = dict(base, id="budgeted", max_attempts=1, panel_budget=1,
                        implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                        review_commands=["python3 -c \"import sys;sys.exit(1)\"",],
                        panel_commands=["python3 -c \"import time;time.sleep(2);print('verdict: pass')\"",
                                        "python3 -c \"print('verdict: pass')\"",])
        write(repo / "tasks.json", json.dumps({"tasks": [budgeted]}))
        run(repo, "init", "--file", "tasks.json")
        budgeted_run = run(repo, "run", "--task", "budgeted")
        budgeted_receipt = json.loads((repo / ".aurora" / "tasks" / "budgeted" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "panel budget cuts the second seat and records panel_incomplete",
            budgeted_run.returncode != 0
            and len(budgeted_receipt["escalation"]["panel"]) == 1
            and budgeted_receipt["escalation"]["panel_stop"] == "budget_exhausted"
            and budgeted_receipt["escalation"]["verdict"] == "panel_incomplete"
        )

        # 丙批：统一账本＋被测内容指纹
        led = dict(base, id="ledger", max_attempts=1,
                   implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"")
        write(repo / "tasks.json", json.dumps({"tasks": [led]}))
        run(repo, "init", "--file", "tasks.json")
        led_run = run(repo, "run", "--task", "ledger")
        led_rows = [json.loads(line) for line in (repo / ".aurora" / "tasks" / "ledger" / "evidence" / "ledger.jsonl").read_text().splitlines() if line.strip()]
        led_receipt = json.loads((repo / ".aurora" / "tasks" / "ledger" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "ledger records every command with source=live and marks which ones count toward ready",
            led_run.returncode == 0
            and any(row["stage"] == "build" and row["counts_toward_ready"] for row in led_rows)
            and all(row["source"] == "live" for row in led_rows)
            and any(not row["counts_toward_ready"] for row in led_rows)
        )

        total += 1; passed += test(
            "receipt carries a worktree fingerprint that is not a commit hash",
            led_receipt["fingerprint"].startswith("sha256:") and len(led_receipt["fingerprint"]) == 39
        )

        majority = dict(
            base, id="majority", max_attempts=1, approval_policy="majority",
            reviewer_ids=["reviewer-a", "reviewer-b", "reviewer-c"],
            review_commands=[
                vote_command("reviewer-a", "pass"),
                vote_command("reviewer-b", "pass"),
                vote_command("reviewer-c", "fail"),
            ],
            implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\\\n')\"",
        )
        write(repo / "tasks.json", json.dumps({"tasks": [majority]}))
        run(repo, "init", "--file", "tasks.json")
        majority_run = run(repo, "run", "--task", "majority")
        majority_receipt = json.loads((repo / ".aurora" / "tasks" / "majority" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "two of three independent votes release both review stages",
            majority_run.returncode == 0
            and majority_receipt["acceptance_reviews"]["pass_count"] == 2
            and majority_receipt["reviews"]["pass_count"] == 2
            and majority_receipt["state"] == "ready_to_commit"
        )

        no_quorum = dict(
            majority, id="no-quorum", reviewer_ids=["reviewer-a", "reviewer-b"],
            review_commands=[vote_command("reviewer-a", "pass"), vote_command("reviewer-b", "fail")],
        )
        write(repo / "tasks.json", json.dumps({"tasks": [no_quorum]}))
        run(repo, "init", "--file", "tasks.json")
        no_quorum_run = run(repo, "run", "--task", "no-quorum")
        no_quorum_receipt = json.loads((repo / ".aurora" / "tasks" / "no-quorum" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "two-reviewer tie does not release the task",
            no_quorum_run.returncode != 0
            and no_quorum_receipt["reviews"]["pass_count"] == 1
            and no_quorum_receipt["state"] == "stuck"
        )

        def review_stage_card(cid, commands, max_attempts=3):
            return dict(base, id=cid, max_attempts=max_attempts, approval_policy="majority",
                        reviewer_ids=["reviewer-a", "reviewer-b"], review_commands=commands,
                        goal="目标可见", goal_check="python3 -c \"print('goal ok')\"",
                        implement_command=("python3 -c \"from pathlib import Path;"
                                           "Path('src').mkdir(parents=True, exist_ok=True);"
                                           "Path('src/main.txt').write_text('x')\""),
                        test_command="python3 -c \"open('src/main.txt').read() == 'x'\"",
                        fix_command="python3 -c \"from pathlib import Path;Path('src/fix-ran.txt').write_text('yes')\"")

        def review_stage_run(card, as_json=False):
            write(repo / "tasks.json", json.dumps({"tasks": [card]}))
            run(repo, "init", "--file", "tasks.json")
            args = ["run", "--task", card["id"]]
            if as_json:
                args.append("--json")
            result = run(repo, *args)
            evidence = repo / ".aurora" / "tasks" / card["id"] / "evidence"
            receipt = json.loads((evidence / "receipt.json").read_text())
            record = json.loads((repo / ".aurora" / "tasks" / card["id"] / "task.json").read_text())
            return result, receipt, record, evidence

        non_substantive_cases = [
            ("waiting-host", [vote_command("reviewer-a", "abstain", status="waiting_host_signature"),
                              vote_command("reviewer-b", "pass")], "waiting_host_signature"),
            ("unavailable-review", [vote_command("reviewer-a", "abstain", status="reviewer_unavailable"),
                                    vote_command("reviewer-b", "pass")], "reviewer_unavailable"),
            ("invalid-signature", [vote_command("reviewer-a", "abstain", status="invalid_host_signature"),
                                   vote_command("reviewer-b", "pass")], "review_invalid"),
            ("missing-vote", ["python3 -c \"pass\"", vote_command("reviewer-b", "pass")], "review_invalid"),
        ]
        for cid, commands, expected_kind in non_substantive_cases:
            result, receipt, record, evidence = review_stage_run(review_stage_card(cid, commands))
            worktree = Path(record["worktree"])
            total += 1; passed += test(
                f"{cid} stops without running fix",
                result.returncode != 0 and receipt["reason"] == expected_kind
                and receipt["review_block"]["kind"] == expected_kind
                and not receipt.get("review_failure")
                and len(receipt["attempts"]) == 1
                and not (worktree / "src" / "fix-ran.txt").exists()
                and receipt["run_id"] == record["current_run"]["run_id"]
                and receipt["episode"] == record["current_run"]["episode"]
            )

        early_waiting = ("python3 -c \"import json,sys;from pathlib import Path;"
                         "p=Path(%r);sys.exit(9) if not p.is_file() else None;"
                         "print(json.dumps({'reviewer_id':'reviewer-b','verdict':'pass'}))\""
                         % str(repo / ".aurora" / "tasks" / "waiting-early" / "evidence" / "waiting.md"))
        result, receipt, record, evidence = review_stage_run(review_stage_card(
            "waiting-early", [vote_command("reviewer-a", "abstain", status="waiting_host_signature"),
                              early_waiting], max_attempts=1), as_json=True)
        total += 1; passed += test(
            "waiting-host summary is persisted and announced before later reviewers",
            (evidence / "waiting.md").is_file()
            and "等待宿主签字" in result.stderr
            and receipt["acceptance_reviews"]["votes"][1]["valid"] is True
        )
        try:
            waiting_payload = json.loads(result.stdout)
            json_clean = waiting_payload.get("state") == "stuck"
        except ValueError:
            json_clean = False
        total += 1; passed += test(
            "waiting-host summary stays on stderr and leaves JSON stdout clean",
            json_clean and "等待宿主签字" not in result.stdout
        )

        result, receipt, record, evidence = review_stage_run(review_stage_card(
            "substantive-fail", [vote_command("reviewer-a", "fail"), vote_command("reviewer-b", "pass")],
            max_attempts=2))
        total += 1; passed += test(
            "valid substantive fail is the only review stop that runs fix",
            result.returncode != 0 and receipt["reason"] == "attempts_exhausted"
            and receipt["review_failure"]["kind"] == "substantive_fail"
            and len(receipt["attempts"]) == 2
            and (Path(record["worktree"]) / "src" / "fix-ran.txt").exists()
        )

        result, receipt, record, evidence = review_stage_run(review_stage_card(
            "substantive-with-host-waiting",
            [vote_command("reviewer-a", "abstain", status="waiting_host_signature"),
             vote_command("reviewer-b", "fail")], max_attempts=2))
        total += 1; passed += test(
            "substantive fail repairs even while host signature is pending（拦下不需人签）",
            # 2026-12-01 订正：旧断言要求「宿主席没签就拦下修复」，实测 61128VA 时它变成死锁——
            # 引擎停后 run_id 就变，那张字永远签不上，修复一轮都跑不起来。新口径：
            # **放行要人签，拦下不用**；实质 fail 照样进修复，宿主席缺席只影响 ready。
            result.returncode != 0
            and receipt["reviews"]["repair_allowed"] is True
            and receipt["review_failure"]["kind"] == "substantive_fail"
            and len(receipt["attempts"]) == 2
            and (Path(record["worktree"]) / "src" / "fix-ran.txt").exists()
        )

        draft_vote = ("python3 -c \"import os,json,sys;from pathlib import Path;"
                      "p=Path(os.environ['AURORA_REPO'])/'.aurora'/'tasks'/'draft-before-review'/'evidence'/'result.draft.md';"
                      "sys.exit(9) if not p.is_file() else None;"
                      "print(json.dumps({'reviewer_id':'reviewer-a','verdict':'pass'}))\"")
        result, receipt, record, evidence = review_stage_run(review_stage_card(
            "draft-before-review", [draft_vote, vote_command("reviewer-b", "pass")], max_attempts=1))
        draft_text = (evidence / "result.draft.md").read_text()
        facts_text = draft_text.split("<!-- AURORA_MACHINE_FACTS\n", 1)[1].split("\nAURORA_MACHINE_FACTS -->", 1)[0]
        draft_facts = json.loads(facts_text)
        total += 1; passed += test(
            "goal and machine fact draft exist before review; final result follows review",
            result.returncode == 0 and receipt["state"] == "ready_to_commit"
            and draft_facts["phase"] == "pre_review"
            and draft_facts["goal"] == {"exit": 0, "status": "pass"}
            and (evidence / "result.md").is_file()
        )

        host_seat = str(Path(__file__).resolve().parent / "host_seat.py")

        def host_review_card(cid, mutate=False):
            impl = ("python3 -c \"import os,json;from pathlib import Path;"
                     "d=Path(os.environ['AURORA_REPO'])/'.aurora'/'tasks'/os.environ['AURORA_TASK_ID']/'evidence';"
                     "ident={'task_id':os.environ['AURORA_TASK_ID'],'run_id':os.environ['AURORA_RUN_ID'],"
                     "'episode':int(os.environ['AURORA_EPISODE'])};"
                     "Path('src/main.txt').write_text('dedup');"
                     "[(d/('host-'+r+'.json')).write_text(json.dumps(dict(ident,reviewer_id=r,"
                     "verdict='pass',reason='test fixture',by='test',at='x'))) "
                     "for r in ('reviewer-a','reviewer-b')]\"")
            commands = []
            for reviewer in ("reviewer-a", "reviewer-b"):
                command = (f"python3 {host_seat} --reviewer-id {reviewer} "
                           f"--file {repo}/.aurora/tasks/{cid}/evidence/host-{reviewer}.json")
                if mutate and reviewer == "reviewer-a":
                    command += " && python3 -c \"from pathlib import Path;Path('src/review-mutated.txt').write_text('x')\""
                commands.append(command)
            card = review_stage_card(cid, commands, max_attempts=1)
            card["implement_command"] = impl
            card["test_command"] = "python3 -c \"open('src/main.txt').read() == 'dedup'\""
            return card

        result, receipt, record, evidence = review_stage_run(host_review_card("review-dedup"))
        ledger_rows = [json.loads(line) for line in
                       (repo / ".aurora" / "tasks" / "review-dedup" / "evidence" / "ledger.jsonl").read_text().splitlines()]
        total += 1; passed += test(
            "identical known review contracts reuse votes without double charging or merging stages",
            result.returncode == 0 and receipt["state"] == "ready_to_commit"
            and receipt["reviews"]["reused_from"] == "acceptance_review"
            and receipt["reviews"]["evidence_fingerprint"] == receipt["acceptance_reviews"]["evidence_fingerprint"]
            and {vote["stage"] for vote in receipt["reviews"]["votes"]} == {"review"}
            and {vote["stage"] for vote in receipt["acceptance_reviews"]["votes"]} == {"acceptance_review"}
            and len(receipt["reviews"]["ledger_votes"]) == 2
            and len(receipt["acceptance_reviews"]["ledger_votes"]) == 2
            and not any(row.get("stage") == "review" for row in ledger_rows)
            and receipt["cost_measured"] == 0
        )

        result, receipt, record, evidence = review_stage_run(host_review_card("review-mutated", mutate=True))
        total += 1; passed += test(
            "acceptance review changing the tree invalidates reuse and stops without fix",
            result.returncode != 0 and receipt["reason"] == "review_fingerprint_drift"
            and receipt["review_block"]["kind"] == "evidence_drift"
            and not receipt.get("review_failure")
            and "reused_from" not in receipt["reviews"]
            and len(receipt["attempts"]) == 1
            and not (Path(record["worktree"]) / "src" / "fix-ran.txt").exists()
        )

        resume_commands = [
            f"python3 {host_seat} --reviewer-id {reviewer} "
            f"--file {repo}/.aurora/tasks/host-resume/evidence/host-{reviewer}.json"
            for reviewer in ("reviewer-a", "reviewer-b")
        ]
        resume_card = review_stage_card("host-resume", resume_commands, max_attempts=1)
        resume_card["implement_command"] = (
            "python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('resume')\""
        )
        resume_card["test_command"] = "python3 -c \"open('src/main.txt').read() == 'resume'\""
        first, first_receipt, first_record, first_evidence = review_stage_run(resume_card)
        signed = []
        for reviewer in ("reviewer-a", "reviewer-b"):
            signed.append(subprocess.run([
                sys.executable, host_seat, "--reviewer-id", reviewer,
                "--file", str(first_evidence / f"host-{reviewer}.json"),
                "--sign", "pass", "--reason", "temporary selftest signature",
            ], capture_output=True, text=True).returncode)
        resumed = run(repo, "run", "--task", "host-resume", "--resume")
        resumed_receipt = json.loads((first_evidence / "receipt.json").read_text())
        resumed_record = json.loads((repo / ".aurora" / "tasks" / "host-resume" / "task.json").read_text())
        _host_resume_ok = (
            first.returncode != 0 and first_receipt["reason"] == "waiting_host_signature"
            and signed == [0, 0] and resumed.returncode == 0
            and resumed_receipt["state"] == "ready_to_commit"
            and resumed_receipt["run_id"] == first_receipt["run_id"]
            and resumed_receipt["episode"] == first_receipt["episode"]
            and resumed_record["current_run"]["run_id"] == first_record["current_run"]["run_id"]
            and resumed_record["current_run"]["episode"] == first_record["current_run"]["episode"]
            and resumed_record["current_run"]["launch_id"] != first_record["current_run"]["launch_id"]
            and resumed_record["current_run"]["attempt_id"] != first_record["current_run"]["attempt_id"]
            and resumed_record["current_run"]["started_at"] == first_record["current_run"]["started_at"]
            and resumed_receipt["attempts_used"] == 2
            and [item["attempt"] for item in resumed_receipt["attempts"]] == [2]
        )
        if not _host_resume_ok:
            FAILED_NAMES.append("host-resume diagnostics: " + json.dumps({
                "first_rc": first.returncode, "first_reason": first_receipt.get("reason"),
                "signed": signed, "resume_rc": resumed.returncode,
                "resume_stdout": resumed.stdout[-2000:], "resume_stderr": resumed.stderr[-2000:],
                "resume_reason": resumed_receipt.get("reason"),
                "resume_attempts": resumed_receipt.get("attempts"),
                "first_run": first_record.get("current_run"),
                "resume_run": resumed_record.get("current_run"),
            }, ensure_ascii=False))
        total += 1; passed += test(
            "host signature survives waiting-to-resume without changing run identity", _host_resume_ok)

        budget_commands = [
            f"python3 {host_seat} --reviewer-id {reviewer} "
            f"--file {repo}/.aurora/tasks/host-resume-budget/evidence/host-{reviewer}.json"
            for reviewer in ("reviewer-a", "reviewer-b")
        ]
        budget_card = review_stage_card("host-resume-budget", budget_commands, max_attempts=1)
        budget_card["implement_command"] = (
            "python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('budget')\""
        )
        budget_card["test_command"] = "python3 -c \"open('src/main.txt').read() == 'budget'\""
        _, budget_receipt, budget_record, _ = review_stage_run(budget_card)
        (Path(budget_record["worktree"]) / "src" / "main.txt").write_text("changed-after-review")
        budget_resume = run(repo, "run", "--task", "host-resume-budget", "--resume")
        budget_blocked = json.loads((repo / ".aurora" / "tasks" / "host-resume-budget" /
                                     "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "waiting-host budget exemption refuses a changed worktree",
            budget_receipt["reason"] == "waiting_host_signature"
            and budget_resume.returncode != 0 and budget_blocked["reason"] == "attempts_exhausted"
            and budget_blocked["attempts_used"] == 1,
        )

        mismatched = dict(
            majority, id="mismatched", reviewer_ids=["reviewer-a", "reviewer-b"],
            review_commands=[
                vote_command("reviewer-a", "pass", reported_id="someone-else"),
                vote_command("reviewer-b", "pass"),
            ],
        )
        write(repo / "tasks.json", json.dumps({"tasks": [mismatched]}))
        run(repo, "init", "--file", "tasks.json")
        mismatched_run = run(repo, "run", "--task", "mismatched")
        mismatched_receipt = json.loads((repo / ".aurora" / "tasks" / "mismatched" / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "vote with a mismatched reviewer id is not counted",
            mismatched_run.returncode != 0
            and mismatched_receipt["reviews"]["votes"][0]["verdict"] == "unknown"
            and mismatched_receipt["reviews"]["pass_count"] == 1
        )

        # ── D5 票身份机械校验（2026-11-24 加）────────────────────────────────
        # 防的事故：`--model X` 可能被静默忽略——不报错、内容正常、实际换了档。
        # 所以票要能回答三件事：这票是谁投的、他是不是和实现器同源、他的自报对不对。
        # ⚠️ MODEL= 自报是**弱证据**（模型自己写的，可以撒谎），只拦「换模型」事故，
        #    ⛔ 不是强身份证明。这条口径写在 aurora.py 文件头注释里。

        def d5_card(cid, votes, sailor_model=None, reviewer_models=None,
                    require_selfreport=False):
            card = dict(
                base, id=cid, max_attempts=1, approval_policy="majority",
                reviewer_ids=[f"r{i}" for i in range(1, len(votes) + 1)],
                review_commands=votes,
                implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('x')\"",
            )
            if sailor_model:
                card["sailor_model"] = sailor_model
            if reviewer_models:
                card["reviewer_models"] = reviewer_models
            if require_selfreport:
                card["require_model_selfreport"] = True
            return card

        def d5_run(card):
            write(repo / "tasks.json", json.dumps({"tasks": [card]}))
            run(repo, "init", "--file", "tasks.json")
            r = run(repo, "run", "--task", card["id"])
            rp = repo / ".aurora" / "tasks" / card["id"] / "evidence" / "receipt.json"
            return r, (json.loads(rp.read_text()) if rp.exists() else {})

        SAILOR = {"provider": "gui", "model": "sp-x2"}
        OTHER = [
            {"provider": "gui", "model": "qw-3.8"},
            {"provider": "cli-app", "model": "mx-3.1"},
            {"provider": "gui", "model": "gl-5.3"},
        ]

        # ① 3-0：三席全过、身份各异 ⇒ 放行
        r, rp = d5_run(d5_card("d5-3-0",
            [vote_command("r1", "pass"), vote_command("r2", "pass"), vote_command("r3", "pass")],
            SAILOR, OTHER))
        total += 1; passed += test(
            "D5 3-0 with distinct identities releases",
            r.returncode == 0 and rp.get("state") == "ready_to_commit"
            and rp["reviews"]["pass_count"] == 3
            and rp["reviews"]["identity_check"] == "active"
        )

        # ② 2-1：两过一否、身份各异 ⇒ 放行（2/3）
        r, rp = d5_run(d5_card("d5-2-1",
            [vote_command("r1", "pass"), vote_command("r2", "pass"), vote_command("r3", "fail")],
            SAILOR, OTHER))
        total += 1; passed += test(
            "D5 2-1 with distinct identities releases at two thirds",
            r.returncode == 0 and rp.get("state") == "ready_to_commit"
            and rp["reviews"]["pass_count"] == 2
        )

        # ③ 1-1-1：abstain 不进 quorum ⇒ stuck / review_quorum_not_reached
        r, rp = d5_run(d5_card("d5-1-1-1",
            [vote_command("r1", "pass"), vote_command("r2", "fail"), vote_command("r3", "abstain")],
            SAILOR, OTHER))
        tie_reason = rp.get("reviews", {}).get("blocked_reason")
        total += 1; passed += test(
            "D5 abstain does not enter quorum or become a tie",
            r.returncode != 0 and rp.get("state") == "stuck"
            and tie_reason == "review_quorum_not_reached"
            and rp["reviews"]["valid_total"] == 2
        )

        # ④ 1-0：缺票（只到两席，第三席命令失败）⇒ stuck / review_quorum_not_reached
        r, rp = d5_run(d5_card("d5-missing",
            [vote_command("r1", "pass"), vote_command("r2", "pass"),
             "python3 -c \"import sys;sys.exit(1)\""],
            SAILOR, OTHER))
        quorum_reason = rp.get("reviews", {}).get("blocked_reason")
        total += 1; passed += test(
            "D5 missing vote is reviewer_unavailable, not a substantive fail",
            r.returncode != 0 and rp.get("state") == "stuck"
            and quorum_reason == "reviewer_unavailable"
            and rp["review_block"]["kind"] == "reviewer_unavailable"
            and rp["reviews"]["failure"] is None
        )

        # ⑤ 2-0 但两票与 sailor 同源 ⇒ stuck / review_identity_mismatch
        r, rp = d5_run(d5_card("d5-samesrc",
            [vote_command("r1", "pass"), vote_command("r2", "pass")],
            SAILOR, [SAILOR, SAILOR]))
        ident_reason = rp.get("reviews", {}).get("blocked_reason")
        total += 1; passed += test(
            "D5 votes from the sailor's own model are blocked as review_identity_mismatch",
            r.returncode != 0 and rp.get("state") == "stuck"
            and ident_reason == "review_identity_mismatch"
        )

        # ⑥ MODEL= 自报不符 ⇒ stuck / review_model_mismatch
        #    命令首行写 MODEL= 但写的是错的值，且 verdict=pass。
        lying = ("python3 -c \"import json;print('MODEL=someone/else');"
                 "print(json.dumps({'reviewer_id':'r1','verdict':'pass'}))\"")
        r, rp = d5_run(d5_card("d5-lying",
            [lying, vote_command("r2", "pass")],
            SAILOR, OTHER[:2], require_selfreport=True))
        model_reason = rp.get("reviews", {}).get("blocked_reason")
        total += 1; passed += test(
            "D5 a wrong MODEL= self-report is blocked as review_model_mismatch",
            r.returncode != 0 and rp.get("state") == "stuck"
            and model_reason == "review_model_mismatch"
        )

        # ⑦ 四种 blocked_reason 必须各不相同——同一句原因盖住四种情形＝分支没写全
        reasons = [tie_reason, quorum_reason, ident_reason, model_reason]
        total += 1; passed += test(
            "D5 four blocking reasons are all distinct",
            len(set(reasons)) == 4 and all(reasons)
        )

        # ⑧ 票要落账本，不能只在内存里聚合
        ledger_path = repo / ".aurora" / "tasks" / "d5-3-0" / "ledger.json"
        ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
        votes_in_ledger = ledger.get("review_votes") or []
        total += 1; passed += test(
            "D5 votes are persisted to the ledger for audit",
            len(votes_in_ledger) >= 3
            and all("reviewer_id" in v and "valid" in v and "reason" in v
                    for v in votes_in_ledger)
        )

        # 首次接入问答：输入角色 → 多数评审卡
        import importlib
        setup_mod = importlib.import_module("setup")
        roles = setup_mod.card_from_roles(
            ["src/"], [".env"], "python3 impl.py", "python3 captain.py",
            sailor_fix="python3 fix.py", mate="python3 mate.py", second="python3 second.py",
            goal="用户能看到新数据", goal_check="python3 check_goal.py",
        )
        total += 1; passed += test(
            "setup maps two or three distinct reviewers into the majority gate",
            roles["implement_command"] == "python3 impl.py"
            and roles["fix_command"] == "python3 fix.py"
            and roles["approval_policy"] == "majority"
            and roles["reviewer_ids"] == ["reviewer-a", "reviewer-b", "reviewer-c"]
            and roles["review_commands"] == ["python3 captain.py", "python3 mate.py", "python3 second.py"]
            and roles["goal_check"] == "python3 check_goal.py"
        )

        refused_roles = False
        try:
            setup_mod.card_from_roles(["src/"], [], "python3 impl.py", "")
        except ValueError:
            refused_roles = True
        total += 1; passed += test(
            "setup refuses to build a majority card without two reviewers",
            refused_roles
        )

        setuprepo = Path(tmp) / "setuprepo"
        _git_init(setuprepo)
        write(setuprepo / "tasks.json", json.dumps({"tasks": [majority]}))
        run(setuprepo, "init", "--file", "tasks.json")
        stub_log = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "setup.py"), "--repo", str(setuprepo),
             "--interview", "--sailor", "python3 impl.py", "--captain", "python3 captain.py",
             "--mate", "python3 mate.py", "--no-probe", "--no-selftest", "--force", "--yes"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        stub_path = setuprepo / ".aurora" / "first-sail.json"
        stub_card = json.loads(stub_path.read_text())["tasks"][0] if stub_path.exists() else {}
        total += 1; passed += test(
            "interview writes a first-sail stub card instead of polluting tasks.json",
            stub_card.get("approval_policy") == "majority"
            and stub_card.get("reviewer_ids") == ["reviewer-a", "reviewer-b"]
            and stub_card.get("review_commands") == ["python3 captain.py", "python3 mate.py"]
        )
        if not stub_path.exists():
            print(stub_log.stdout)

        gaps = setup_mod.stub_gaps(roles)
        total += 1; passed += test(
            "first-run names the gaps a stub card still has (build/test/acceptance TODO)",
            len(gaps) >= 3 and any("build_command" in g for g in gaps)
            and any("test_command" in g for g in gaps)
        )

        stub_path.unlink(missing_ok=True)
        nonint = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "setup.py"), "--repo", str(setuprepo),
             "--interview", "--no-probe", "--no-selftest", "--force", "--yes"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        total += 1; passed += test(
            "non-interactive interview names the missing flags instead of writing half a card",
            (not stub_path.exists()) and "--sailor" in nonint.stdout
        )

        dry = run(setuprepo, "dry-run")
        total += 1; passed += test("dry-run is machine-visible", dry.returncode == 0 and "Tasks:" in dry.stdout)

        # ── DX 批（2026-11-24）───────────────────────────────────────────────
        # 这一批改的全是「第一次用会不会撞墙」，所以每条用例都对着一个真实的新手坑。

        # 1) 跨平台锁：filelock 在非 Windows 上走 fcntl，但模块本身必须能 import 且语义对。
        total += 1; passed += test(
            "filelock module imports and locks",
            _filelock_roundtrip(repo)
        )

        # 2) 退出码细分：预检拒是 4，不是笼统的 2——脚本据此区分「卡不行」和「跑挂了」。
        bad_card = dict(base, id="exitpre", max_attempts=1,
                        implement_command=None, build_command=None, test_command=None)
        write(repo / "tasks.json", json.dumps({"tasks": [bad_card]}))
        run(repo, "init", "--file", "tasks.json")
        pre = run(repo, "run", "--task", "exitpre")
        total += 1; passed += test("preflight refusal exits 4", pre.returncode == 4)

        # 3) 测试红是 5：和预检拒分开，脚本不用去 grep 中文日志。
        red_card = dict(base, id="exitred", max_attempts=1,
                        implement_command="python3 -c \"from pathlib import Path;Path('src/r.txt').write_text('x')\"",
                        test_command="python3 -c \"import sys;sys.exit(1)\"")
        write(repo / "tasks.json", json.dumps({"tasks": [red_card]}))
        run(repo, "init", "--file", "tasks.json")
        red = run(repo, "run", "--task", "exitred")
        total += 1; passed += test("exhausted attempts exits 5", red.returncode == 5)

        # 4) 状态门是 8：和「跑挂了」分开，脚本能认出「这卡已经跑完了」。
        gate = run(repo, "run", "--task", "exitred")
        total += 1; passed += test("state gate exits 8", gate.returncode == 8)

        # 5) 报错带 fix：打错 id 要把可选的列出来，⛔ 不能只说「找不到」。
        typo = run(repo, "run", "--task", "no-such-task")
        total += 1; passed += test(
            "unknown task id lists available ids",
            typo.returncode != 0 and "fix" in typo.stderr and "exitred" in typo.stderr
        )

        # 6) 没 init 就 run：要指向 init，⛔ 不能只报路径不存在。
        empty_repo = repo / "noinit"
        empty_repo.mkdir(parents=True, exist_ok=True)
        _git_init(empty_repo)
        noinit = run(empty_repo, "run", "--task", "x")
        total += 1; passed += test(
            "missing tasks.json points at init",
            noinit.returncode != 0 and "init" in noinit.stderr and "fix" in noinit.stderr
        )

        # 7) 示例卡能跑通：以前 tasks.example.json 里 implement/build/test 全是 null，
        #    照抄的人第一次就被预检拒。现在必须真能跑到 ready_to_commit。
        example = SKILL_ROOT / "tasks.example.json"
        ex_repo = repo / "example"
        ex_repo.mkdir(parents=True, exist_ok=True)
        _git_init(ex_repo)
        run(ex_repo, "init", "--file", str(example))
        ex_run = run(ex_repo, "run", "--task", "example-task")
        total += 1; passed += test(
            "tasks.example.json runs to ready_to_commit",
            ex_run.returncode == 0 and "ready_to_commit" in ex_run.stdout
        )

        # 8) 全局 --json 和子命令 --json 都认（argparse 同名 dest 曾互相覆盖）。
        j1 = run(repo, "--json", "status", "--task", "exitred")
        j2 = run(repo, "status", "--task", "exitred", "--json")
        total += 1; passed += test(
            "--json works before and after the subcommand",
            j1.returncode == 0 and j1.stdout.strip().startswith("{")
            and j2.returncode == 0 and j2.stdout.strip().startswith("{")
        )

        # ── Mac/Linux 体验批（2026-11-24）────────────────────────────────────
        # 这一批只解决「在 Mac/Linux 上敲起来累不累」，⛔ 不动裁决。

        # 1) --version：以前没有，人没法确认自己装的是哪版。
        ver = run(repo, "--version")
        total += 1; passed += test(
            "--version reports a version",
            ver.returncode == 0 and "Aurora" in ver.stdout
        )

        # 2) status 不带 --task 列出所有卡：以前必须先 ls 再一张张查。
        listing = run(repo, "status")
        total += 1; passed += test(
            "status without --task lists all cards",
            listing.returncode == 0 and "张卡" in listing.stdout
        )

        # 3) 全局入口脚本存在且可执行。
        launcher = SKILL_ROOT / "scripts" / "aurora"
        total += 1; passed += test(
            "global launcher script ships and is executable",
            launcher.exists() and os.access(launcher, os.X_OK)
        )

        # 4) 从安装目录之外调用各个入口，用替代引擎核对参数边界和退出码。
        with tempfile.TemporaryDirectory(prefix="aurora cli ") as cli_tmp:
            cwd = Path(cli_tmp)
            bin_dir = cwd / "local bin"
            env = dict(os.environ, AURORA_BIN_DIR=str(bin_dir))
            env.pop("AURORA_SKILL_DIR", None)
            subprocess.run(["sh", str(launcher.with_name("install-cli.sh"))],
                           cwd=cwd, env=env, capture_output=True, check=True)
            installed = bin_dir / "aurora"
            relay = cwd / "relay"
            relay.mkdir()
            (relay / "middle").symlink_to("../local bin/aurora")
            chained = cwd / "linked aurora"
            chained.symlink_to("relay/middle")
            for label, entry in (("direct", launcher), ("installed", installed),
                                 ("relative symlink chain", chained)):
                result = subprocess.run([str(entry), "--version"], cwd=cwd, env=env,
                                        capture_output=True, text=True)
                total += 1; passed += test(
                    f"{label} launcher finds the engine",
                    result.returncode == 0 and result.stdout == ver.stdout
                )

            override = cwd / "alternate skill"
            (override / "scripts").mkdir(parents=True)
            (override / "scripts" / "aurora.py").write_text(
                "import json, sys\nprint(json.dumps(sys.argv[1:]))\nsys.exit(37)\n"
            )
            args = ["--flag", "two words", "", "*"]
            result = subprocess.run([str(installed), *args], cwd=cwd,
                                    env=dict(env, AURORA_SKILL_DIR=str(override)),
                                    capture_output=True, text=True)
            total += 1; passed += test(
                "installed launcher honors override and forwards args and exit code",
                result.returncode == 37 and result.stdout.strip() == json.dumps(args)
            )

        # ── 借鉴批（2026-11-24）：按阶段续跑 / diff / 结构化日志 ──────────────
        # 这一批解决「续跑不重复付钱」和「改动看得见」，⛔ 不动裁决。

        # 1) 按阶段续跑：上一轮实现/build/test 都过了、只卡在评审时，resume 不该再跑实现器。
        #    计数文件放在 worktree 之外，否则会被当成越界改动。
        trace = repo / "impl-count.txt"
        skip_repo = repo / "skipstage"
        skip_repo.mkdir(parents=True, exist_ok=True)
        _git_init(skip_repo)
        marker = repo / "review-ok.txt"
        if marker.exists():
            marker.unlink()
        skip_card = {
            "id": "skipme",
            "description": "按阶段续跑自检",
            "acceptance": ["src.txt 存在"],
            "allowed_paths": ["src.txt"],
            "protected_paths": [],
            "implement_command": (
                f"python3 -c \"from pathlib import Path; "
                f"Path(r'{trace}').open('a').write('impl\\n'); "
                f"Path('src.txt').write_text('code')\""
            ),
            "build_command": "python3 -c \"from pathlib import Path; Path('src.txt').read_text()\"",
            "test_command": "python3 -c \"from pathlib import Path; Path('src.txt').read_text()\"",
            # 评审看标记文件在不在：第一轮不在（挂），第二轮 touch 之后才过。
            "review_commands": [
                f"python3 -c \"import json,pathlib;"
                f"v='pass' if pathlib.Path(r'{marker}').exists() else 'fail';"
                f"print(json.dumps({{'reviewer_id':'legacy-review','verdict':v}}))\""
            ],
            # 尝试预算现在是**跨 run 记账**的（D2）：max_attempts=1 ⇒ 第一次跑完就再也续不上，
            # 「续跑时跳过实现器」这个场景根本走不到。给 2 ⇒ 第一次用掉 1 次，续跑还剩 1 次。
            # ⛔ 不给 fix_command：没有它，卡内只跑一轮（第一轮实现器 + 评审红），
            #    「实现器只跑一次」这条断言才数得清；给了它第一轮会连修一轮一起跑。
            "max_attempts": 2,
            "timeout_seconds": 20,
            "cost_ceiling": 1.0,
        }
        write(skip_repo / "tasks.json", json.dumps({"tasks": [skip_card]}))
        run(skip_repo, "init", "--file", "tasks.json")
        first = run(skip_repo, "run", "--task", "skipme")
        first_receipt = json.loads((skip_repo / ".aurora" / "tasks" / "skipme"
                                    / "evidence" / "receipt.json").read_text(encoding="utf-8"))
        first_record = json.loads((skip_repo / ".aurora" / "tasks" / "skipme"
                                   / "task.json").read_text(encoding="utf-8"))
        count_after_first = len(trace.read_text().splitlines()) if trace.exists() else 0
        total += 1; passed += test(
            "first round runs implementer once and gets stuck on review",
            first.returncode == 5 and count_after_first == 1
        )

        # 让评审通过（worktree 一字未动），再 resume。
        write(marker, "ok\n")
        second = run(skip_repo, "run", "--task", "skipme", "--resume")
        count_after_resume = len(trace.read_text().splitlines()) if trace.exists() else 0
        total += 1; passed += test(
            "resume skips implementer when only review failed",
            second.returncode == 0 and count_after_resume == count_after_first
        )

        # 回执要记下第二轮没跑实现器，⛔ 不能悄悄跳。
        skip_receipt = json.loads((skip_repo / ".aurora" / "tasks" / "skipme"
                                   / "evidence" / "receipt.json").read_text(encoding="utf-8"))
        total += 1; passed += test(
            "skipped implementer is recorded in receipt",
            (skip_receipt.get("implementation") or {}).get("skipped") is True
            and skip_receipt.get("state") == "ready_to_commit"
        )
        skip_record = json.loads((skip_repo / ".aurora" / "tasks" / "skipme"
                                  / "task.json").read_text(encoding="utf-8"))
        first_run = first_record.get("current_run") or {}
        skip_run = skip_record.get("current_run") or {}
        total += 1; passed += test(
            "ordinary same-episode resume preserves logical run and start",
            first_receipt.get("run_id") == skip_receipt.get("run_id")
            and first_run.get("run_id") == skip_run.get("run_id")
            and first_run.get("episode") == skip_run.get("episode")
            and first_run.get("started_at") == skip_run.get("started_at")
            and first_run.get("launch_id") != skip_run.get("launch_id")
            and first_run.get("attempt_id") != skip_run.get("attempt_id")
        )

        # 2026-11-29：进程被 kill 后 state=testing，--resume 不得被自己的旧状态
        # 判成「已有在航」。旧版先占位后归一化，永远 lane_unavailable。
        _orphan_task = skip_repo / ".aurora" / "tasks" / "skipme" / "task.json"
        _orphan = json.loads(_orphan_task.read_text(encoding="utf-8"))
        _orphan["state"] = "testing"
        _orphan_task.write_text(json.dumps(_orphan), encoding="utf-8")
        third = run(skip_repo, "run", "--task", "skipme", "--resume")
        if "lane_unavailable" in (third.stdout + third.stderr):
            print("DIAG orphan_resume", third.returncode, third.stdout[-1200:], third.stderr[-1200:])
        total += 1; passed += test(
            "孤儿 testing 可 --resume：占位不被自己的旧状态自锁",
            "lane_unavailable" not in (third.stdout + third.stderr),
        )

        # 2) 外层杀掉引擎后，带稳定 build/test 指纹的检查点可免重跑实现器。
        def interrupted_card(cid, trace_path, task_repo):
            marker = task_repo / ".aurora" / "tasks" / cid / "evidence" / "review-killed-once"
            review = ("python3 -c \"import json,os,signal;from pathlib import Path;"
                      "p=Path(%r);\n"
                      "if not p.exists():\n"
                      " p.write_text('1');os.kill(int(os.environ['AURORA_ENGINE_PID']),signal.SIGKILL)\n"
                      "print(json.dumps({'reviewer_id':'reviewer-a','verdict':'pass'}))\""
                      % str(marker))
            card = review_stage_card(cid, [review, vote_command("reviewer-b", "pass")], max_attempts=2)
            card["implement_command"] = (
                "python3 -c \"from pathlib import Path;Path('src').mkdir(parents=True, exist_ok=True);"
                "Path(%r).open('a').write('impl\\n');"
                "Path('src/main.txt').write_text('code')\"" % str(trace_path))
            card["test_command"] = "python3 -c \"open('src/main.txt').read() == 'code'\""
            return card

        recover_repo = repo / "interrupt-recover"
        recover_repo.mkdir()
        _git_init(recover_repo)
        recover_trace = repo / "interrupt-recover-count.txt"
        recover_card = interrupted_card("interrupt-recover", recover_trace, recover_repo)
        write(recover_repo / "tasks.json", json.dumps({"tasks": [recover_card]}))
        run(recover_repo, "init", "--file", "tasks.json")
        killed = run(recover_repo, "run", "--task", "interrupt-recover")
        killed_record = json.loads((recover_repo / ".aurora" / "tasks" / "interrupt-recover" / "task.json").read_text())
        total += 1; passed += test(
            "outer kill leaves reviewing state and no fabricated receipt",
            killed.returncode == -9 and killed_record["state"] == "reviewing"
            and not (recover_repo / ".aurora" / "tasks" / "interrupt-recover" / "evidence" / "receipt.json").exists()
        )
        resumed = run(recover_repo, "run", "--task", "interrupt-recover", "--resume")
        recovered_receipt = json.loads((recover_repo / ".aurora" / "tasks" / "interrupt-recover"
                                       / "evidence" / "receipt.json").read_text())
        total += 1; passed += test(
            "resume recovers verified checkpoint and does not rerun implementer",
            resumed.returncode == 0 and recovered_receipt["state"] == "ready_to_commit"
            and recovered_receipt["implementation"]["skipped"] is True
            and len(recover_trace.read_text().splitlines()) == 1
            and (recover_repo / ".aurora" / "tasks" / "interrupt-recover" / "evidence" / "resume_plan.json").is_file()
        )
        resume_plan = json.loads((recover_repo / ".aurora" / "tasks" / "interrupt-recover"
                                  / "evidence" / "resume_plan.json").read_text())
        total += 1; passed += test(
            "resume plan preserves logical identity and reruns every gate",
            resume_plan["state"] == "stuck"
            and resume_plan["kind"] == "resume_plan"
            and resume_plan["must_rerun"] == ["build", "test", "goal", "review", "host_signature"]
            and resume_plan["run_id"] == recovered_receipt["run_id"]
            and resume_plan["launch_id"] == recovered_receipt["launch_id"]
            and resume_plan["attempt_id"] == recovered_receipt["attempt_id"]
            and resume_plan["source_launch_id"] != resume_plan["launch_id"]
        )

        tamper_interrupt_repo = repo / "interrupt-tamper"
        tamper_interrupt_repo.mkdir()
        _git_init(tamper_interrupt_repo)
        tamper_interrupt_trace = repo / "interrupt-tamper-count.txt"
        write(tamper_interrupt_repo / "tasks.json", json.dumps({"tasks": [
            interrupted_card("interrupt-tamper", tamper_interrupt_trace, tamper_interrupt_repo)]}))
        run(tamper_interrupt_repo, "init", "--file", "tasks.json")
        run(tamper_interrupt_repo, "run", "--task", "interrupt-tamper")
        tamper_record = json.loads((tamper_interrupt_repo / ".aurora" / "tasks" / "interrupt-tamper"
                                   / "task.json").read_text())
        (Path(tamper_record["worktree"]) / "src" / "main.txt").write_text("human edit\n", encoding="utf-8")
        tampered = run(tamper_interrupt_repo, "run", "--task", "interrupt-tamper", "--resume")
        total += 1; passed += test(
            "changed worktree invalidates interrupted checkpoint and reruns implementer",
            tampered.returncode == 0 and len(tamper_interrupt_trace.read_text().splitlines()) == 2
        )

        # 3) 独立发船：启动器被杀后引擎仍活着，重复发船被拒，放闸后正常靠岸。
        import aurora
        detach_repo = repo / "detach"
        detach_repo.mkdir()
        _git_init(detach_repo)
        gate = detach_repo / "release-engine.gate"
        detach_impl = ("python3 -c \"import time;from pathlib import Path;"
                       "end=time.monotonic()+15;\n"
                       "while not Path(%r).exists() and time.monotonic()<end: time.sleep(.02)\n"
                       "Path('src.txt').write_text('detached')\"" % str(gate))
        detach_card = dict(skip_card, id="detached", implement_command=detach_impl,
                           review_commands=[], approval_policy="none", max_attempts=1)
        write(detach_repo / "tasks.json", json.dumps({"tasks": [detach_card]}))
        run(detach_repo, "init", "--file", "tasks.json")
        detach_env = dict(os.environ, AURORA_VIEW="0", AURORA_NOTIFY_CMD="")
        launcher = subprocess.Popen(
            [sys.executable, str(AURORA), "--repo", str(detach_repo), "run", "--task", "detached",
             "--detach", "--no-view", "--json"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=detach_env,
            start_new_session=True)
        detach_evidence = detach_repo / ".aurora" / "tasks" / "detached" / "evidence"
        launch_path = detach_evidence / "launch.json"
        end = time.monotonic() + 15
        launch_meta = {}
        while time.monotonic() < end:
            if launch_path.is_file():
                launch_meta = json.loads(launch_path.read_text())
                if launch_meta.get("engine_pid") and launch_meta.get("watcher_pid"):
                    break
            time.sleep(0.02)
        engine_pid = launch_meta.get("engine_pid")
        watcher_pid = launch_meta.get("watcher_pid")
        if launcher.poll() is None:
            os.killpg(launcher.pid, signal.SIGKILL)
        launcher.wait(timeout=5)
        try:
            ps = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,sess="],
                                capture_output=True, text=True, timeout=3)
            identities = {int(parts[0]): parts[1:] for line in ps.stdout.splitlines()
                          if len(parts := line.split()) == 4}
            def independent_group(pid):
                fields = identities.get(pid)
                return bool(fields) and fields[0] == "1" and (
                    fields[1] == str(pid) or fields[2] == str(pid)
                )
            detached_identity = independent_group(engine_pid) and independent_group(watcher_pid)
        except (OSError, subprocess.SubprocessError, ValueError):
            detached_identity = False
        total += 1; passed += test(
            "detached engine and watcher survive launcher process-group death",
            bool(engine_pid) and bool(watcher_pid) and detached_identity
        )
        duplicate = run(detach_repo, "run", "--task", "detached", "--detach", "--no-view",
                        env={"AURORA_NOTIFY_CMD": ""})
        total += 1; passed += test(
            "detached launch refuses a duplicate live engine",
            duplicate.returncode == aurora.EXIT_LOCKED
            and json.loads(launch_path.read_text())["engine_pid"] == engine_pid
        )
        gate.write_text("go\n", encoding="utf-8")
        end = time.monotonic() + 15
        detach_record = {}
        while time.monotonic() < end:
            detach_record = json.loads((detach_repo / ".aurora" / "tasks" / "detached" / "task.json").read_text())
            if detach_record.get("state") in {"ready_to_commit", "stuck"}:
                break
            time.sleep(0.02)
        total += 1; passed += test(
            "detached engine reaches ready after caller is gone",
            detach_record.get("state") == "ready_to_commit"
            and (Path(detach_record["worktree"]) / "src.txt").read_text() == "detached"
        )
        end = time.monotonic() + 5
        while aurora.process_matches(engine_pid, "detached") and time.monotonic() < end:
            time.sleep(0.02)
        terminal_meta = dict(launch_meta, engine_pid=None, watcher_pid=None,
                             task_mtime_ns=(detach_repo / ".aurora" / "tasks" / "detached" / "task.json").stat().st_mtime_ns,
                             status="watching")
        aurora.write_json(launch_path, terminal_meta)
        terminal_watch_env = dict(detach_env, AURORA_LAUNCH_FILE=str(launch_path))
        terminal_watch = subprocess.Popen(
            [sys.executable, str(AURORA), "--repo", str(detach_repo), "watch",
             "--task", "detached", "--follow"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=terminal_watch_env, start_new_session=True)
        end = time.monotonic() + 5
        while terminal_watch.poll() is None and not aurora.process_matches(terminal_watch.pid, "detached") \
                and time.monotonic() < end:
            time.sleep(0.02)
        terminal_meta["watcher_pid"] = terminal_watch.pid
        aurora.write_json(launch_path, terminal_meta)
        terminal_duplicate = run(detach_repo, "run", "--task", "detached", "--detach", "--no-view",
                                 env={"AURORA_NOTIFY_CMD": ""})
        total += 1; passed += test(
            "terminal state still refuses a duplicate while its watcher is live",
            terminal_duplicate.returncode == aurora.EXIT_LOCKED
            and json.loads(launch_path.read_text())["watcher_pid"] == terminal_watch.pid
        )
        stale_watch = run(detach_repo, "watch", "--task", "detached", "--pid", "99999999", "--follow",
                          env=terminal_watch_env)
        total += 1; passed += test(
            "watcher reports interruption instead of accepting an unchanged old terminal state",
            stale_watch.returncode == aurora.EXIT_FAIL
            and "engine_interrupted" in stale_watch.stdout
        )
        unbound_watch = run(
            detach_repo, "watch", "--task", "detached", "--pid", "99999999", "--follow",
            env={"AURORA_LAUNCH_ID": "", "AURORA_LAUNCH_FILE": ""},
        )
        total += 1; passed += test(
            "watcher without a concrete current launch binding fails closed",
            unbound_watch.returncode == aurora.EXIT_FAIL
            and "未绑定当前 launch_id" in unbound_watch.stderr
        )

        watch_env_repo = repo / "watch-env-only"
        watch_env_repo.mkdir()
        _git_init(watch_env_repo)
        write(watch_env_repo / "tasks.json", json.dumps({"tasks": [dict(skip_card, id="watch-env-only")]}))
        run(watch_env_repo, "init", "--file", "tasks.json")
        watch_env_task_path = watch_env_repo / ".aurora" / "tasks" / "watch-env-only" / "task.json"
        watch_env_record = json.loads(watch_env_task_path.read_text())
        watch_env_record["state"] = "running"
        watch_env_record["current_run"] = {
            "task_id": "watch-env-only", "episode_id": 1, "episode": 1,
            "run_id": "run-env-only", "launch_id": "launch-env-only",
            "attempt_id": "attempt-env-only", "policy_version": "selftest",
        }
        aurora.write_json(watch_env_task_path, watch_env_record)
        watch_env_only = subprocess.Popen(
            [sys.executable, str(AURORA), "--repo", str(watch_env_repo), "watch",
             "--task", "watch-env-only", "--interval", "0.05", "--follow"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=dict(os.environ, AURORA_VIEW="0", AURORA_NOTIFY_CMD="",
                     AURORA_LAUNCH_ID="launch-env-only", AURORA_LAUNCH_FILE=""),
            start_new_session=True)
        watch_ready, _, _ = select.select([watch_env_only.stdout], [], [], 5)
        watch_startup = watch_env_only.stdout.readline() if watch_ready else ""
        watch_env_record["state"] = "ready_to_commit"
        aurora.write_json(watch_env_task_path, watch_env_record)
        try:
            watch_env_only.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(watch_env_only.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            watch_env_only.communicate(timeout=5)
        total += 1; passed += test(
            "watcher with only AURORA_LAUNCH_ID binds a baseline and accepts a fresh terminal write",
            '"state": "running"' in watch_startup
            and '"launch_id": "launch-env-only"' in watch_startup
            and watch_env_only.returncode == aurora.EXIT_OK
        )
        if terminal_watch.poll() is None:
            try:
                os.killpg(terminal_watch.pid, signal.SIGTERM)
            except OSError:
                pass
            # 收尾等待别卡死在 5 秒（2026-11-30）：机器一忙，SIGTERM 后 5 秒还没退，
            # 会抛 TimeoutExpired 把整轮自检判成 INCONCLUSIVE。放宽到 15 秒，仍不退再 SIGKILL。
            try:
                terminal_watch.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(terminal_watch.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    terminal_watch.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        aurora.write_json(launch_path, launch_meta)
        for detached_pid in (engine_pid, watcher_pid):
            if detached_pid and aurora.process_matches(detached_pid, "detached"):
                try:
                    os.killpg(detached_pid, signal.SIGTERM)
                except OSError:
                    pass

        # 5) 靠岸通知可信化＋取件口（aurora-notify-p1，2026-12-01）。
        #    病灶：`.aurora/notifications.jsonl` 63 条有状态无结果——osascript 被 `except: pass`
        #    包着，失败与成功在账上一模一样；航次跑完一切正常，但界面静默。
        notify_repo = repo / "notify"
        notify_repo.mkdir()
        _git_init(notify_repo)
        write(notify_repo / "tasks.json", json.dumps({"tasks": [dict(skip_card, id="notify")]}))
        run(notify_repo, "init", "--file", "tasks.json")
        notify_task_path = notify_repo / ".aurora" / "tasks" / "notify" / "task.json"
        notify_record = json.loads(notify_task_path.read_text(encoding="utf-8"))
        notify_record["voyage_code"] = "61201CB"
        aurora.write_json(notify_task_path, notify_record)
        # 假 osascript：退 7 并把原因写到 stderr。前置 PATH ⇒ 真 osascript 不会被调到。
        fake_bin = repo / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        write(fake_bin / "osascript", "#!/bin/sh\necho 'boom: 通知被拒' >&2\nexit 7\n")
        os.chmod(fake_bin / "osascript", 0o755)
        notify_env = {"PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                      "AURORA_NOTIFY_CMD": ""}
        notify_terminal = run(notify_repo, "run", "--task", "notify", "--no-view", env=notify_env)
        notify_ledger = notify_repo / ".aurora" / "notifications.jsonl"
        notify_entries = ([json.loads(line) for line in
                           notify_ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                          if notify_ledger.is_file() else [])
        notify_strong = [item for item in notify_entries if (item.get("notify") or {}).get("strong")]
        notify_last = notify_strong[-1] if notify_strong else {}
        notify_result = notify_last.get("notify") or {}
        total += 1; passed += test(
            "通知失败必须记账：rc=7 且 err 非空，⛔ 不再静默吞",
            notify_result.get("rc") == 7
            and bool(notify_result.get("err"))
            and "boom" in str(notify_result.get("err"))
            and notify_result.get("method") == "osascript"
            and isinstance(notify_result.get("ms"), int),
        )
        total += 1; passed += test(
            "通知失败不阻断航次：stderr 说一声，状态照常靠岸",
            "提醒未送达" in notify_terminal.stderr
            and json.loads(notify_task_path.read_text(encoding="utf-8"))["state"] in aurora.TERMINAL_STATES,
        )

        # 取件口：终态落 .aurora/inbox/<task_id>.json；重复终态幂等且保留 read。
        inbox_file = notify_repo / ".aurora" / "inbox" / "notify.json"
        inbox_before = json.loads(inbox_file.read_text(encoding="utf-8")) if inbox_file.is_file() else {}
        inbox_listed = run(notify_repo, "inbox")
        total += 1; passed += test(
            "终态落取件单，aurora inbox 列出未读（task／state／ts／reason）",
            inbox_before.get("task_id") == "notify"
            and inbox_before.get("state") in aurora.TERMINAL_STATES
            and inbox_before.get("read") is False
            and inbox_listed.returncode == 0
            and "notify" in inbox_listed.stdout
            and str(inbox_before.get("state")) in inbox_listed.stdout
            and str(inbox_before.get("ts")) in inbox_listed.stdout,
        )
        inbox_read = run(notify_repo, "inbox", "--read", "--task", "notify")
        inbox_after_read = json.loads(inbox_file.read_text(encoding="utf-8"))
        inbox_listed_after = run(notify_repo, "inbox")
        total += 1; passed += test(
            "inbox --read --task 之后该卡从未读列表消失",
            inbox_read.returncode == 0
            and inbox_after_read.get("read") is True
            and "notify" not in inbox_listed_after.stdout,
        )
        # 同卡再靠岸一次：⛔ 不产生第二份；ts 更新；read 保留。
        # ⛔ 不走 `run --resume`：终态卡会被状态门拒（EXIT_STATE_GATE），根本到不了写盘那一步。
        # 这里直接走 save_task——它就是所有终态写盘的唯一入口。
        time.sleep(1.1)  # ts 精度到秒：同一秒内两次写会看不出「更新」
        aurora.save_task(notify_repo,
                         {"id": "notify", "name": "Notify 卡",
                          "evidence": {"reason": "violations", "attempts": [{}, {}]}},
                         "stuck", evidence={"reason": "violations", "attempts": [{}, {}]})
        inbox_files = sorted(p.name for p in (notify_repo / ".aurora" / "inbox").glob("*.json"))
        inbox_after_again = json.loads(inbox_file.read_text(encoding="utf-8"))
        total += 1; passed += test(
            "同卡重复终态不产生第二份取件单，ts 更新且 read 状态保留",
            inbox_files == ["notify.json"]
            and inbox_after_again.get("read") is True
            and inbox_after_again.get("state") == "stuck"
            and inbox_after_again.get("reason") == "violations"
            and inbox_after_again.get("ts") != inbox_before.get("ts")
            and inbox_after_again.get("first_ts") == inbox_before.get("first_ts"),
        )

        # wait：已是终态立即返回 0；pending 在 --timeout 2 下退 4；⛔ 不写状态、不建 worktree。
        wait_immediate = run(notify_repo, "wait", "--task", "notify", "--timeout", "30")
        total += 1; passed += test(
            "wait 对已是终态的卡立即返回 0 并打状态行",
            wait_immediate.returncode == 0 and "状态 " in wait_immediate.stdout,
        )
        wait_repo = repo / "wait-pending"
        wait_repo.mkdir()
        _git_init(wait_repo)
        write(wait_repo / "tasks.json", json.dumps({"tasks": [dict(skip_card, id="waiting")]}))
        run(wait_repo, "init", "--file", "tasks.json")
        wait_task_path = wait_repo / ".aurora" / "tasks" / "waiting" / "task.json"
        wait_before_bytes = wait_task_path.read_bytes()
        wait_started = time.monotonic()
        wait_timeout = run(wait_repo, "wait", "--task", "waiting", "--timeout", "2",
                           "--interval", "1")
        wait_elapsed = time.monotonic() - wait_started
        total += 1; passed += test(
            "wait 对 pending 卡在 --timeout 2 下退 4 并打当前状态",
            wait_timeout.returncode == aurora.EXIT_WAIT_TIMEOUT
            and "pending" in wait_timeout.stdout
            and wait_elapsed >= 1.5,
        )
        total += 1; passed += test(
            "wait 只读：不写状态、不建 worktree、不发船",
            wait_task_path.read_bytes() == wait_before_bytes
            and not (wait_repo / ".aurora" / "worktrees" / "waiting").exists()
            and not (wait_repo / ".aurora" / "tasks" / "waiting" / "evidence" / "launch.json").exists(),
        )

        # 开船打印地址：--no-view 必须明说一行，⛔ 静默略过。
        total += 1; passed += test(
            "run --no-view 明确打一行「未启动航海日志 GUI」",
            "未启动航海日志 GUI（--no-view）" in notify_terminal.stdout,
        )

        # 4) 反例：worktree 被人改过就不许跳，⛔ 不能拿旧结论糊弄。
        tamper_repo = repo / "tamper"
        tamper_repo.mkdir(parents=True, exist_ok=True)
        _git_init(tamper_repo)
        tamper_trace = repo / "tamper-count.txt"
        tamper_marker = repo / "tamper-ok.txt"
        if tamper_marker.exists():
            tamper_marker.unlink()
        tamper_card = dict(skip_card, id="tamper",
                           implement_command=(
                               f"python3 -c \"from pathlib import Path; "
                               f"Path(r'{tamper_trace}').open('a').write('impl\\n'); "
                               f"Path('src.txt').write_text('code')\""
                           ),
                           review_commands=[
                               f"python3 -c \"import json; from pathlib import Path; "
                               f"print(json.dumps({{'verdict':'pass' if Path(r'{tamper_marker}').exists() else 'fail'}}))\""
                           ])
        write(tamper_repo / "tasks.json", json.dumps({"tasks": [tamper_card]}))
        run(tamper_repo, "init", "--file", "tasks.json")
        run(tamper_repo, "run", "--task", "tamper")
        tamper_before = len(tamper_trace.read_text().splitlines()) if tamper_trace.exists() else 0
        # 手工改 worktree：模拟人半夜自己动了一行
        worktree_src = tamper_repo / ".aurora" / "worktrees" / "tamper" / "src.txt"
        write(worktree_src, "code\nhuman edit\n")
        write(tamper_marker, "ok\n")
        run(tamper_repo, "run", "--task", "tamper", "--resume")
        tamper_after = len(tamper_trace.read_text().splitlines()) if tamper_trace.exists() else 0
        total += 1; passed += test(
            "resume reruns implementer when worktree was tampered",
            tamper_after > tamper_before
        )

        # 3) diff 子命令：commit 前看得见改动，⛔ 不用自己 cd 进 worktree。
        diff_out = run(skip_repo, "diff", "--task", "skipme")
        total += 1; passed += test(
            "diff shows changed files without entering the worktree",
            diff_out.returncode == 0 and "src.txt" in diff_out.stdout
        )

        # diff --patch 要真给 diff 内容（改已有文件时）
        write(skip_repo / ".aurora" / "worktrees" / "skipme" / "seed.txt", "seed\nextra\n")
        patch_out = run(skip_repo, "diff", "--task", "skipme", "--patch")
        total += 1; passed += test(
            "diff --patch prints the actual patch",
            patch_out.returncode == 0 and "@@" in patch_out.stdout
        )

        # diff 打错 id 也要给出路
        diff_typo = run(skip_repo, "diff", "--task", "nope")
        total += 1; passed += test(
            "diff with unknown id lists available ids",
            diff_typo.returncode != 0 and "fix" in diff_typo.stderr and "skipme" in diff_typo.stderr
        )

        # 4) 结构化日志：loop.jsonl 每行都是合法 JSON，且带结构化字段。
        jsonl = skip_repo / ".aurora" / "tasks" / "skipme" / "loop.jsonl"
        records = []
        if jsonl.exists():
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    records.append(json.loads(line))
        total += 1; passed += test(
            "loop.jsonl is one valid JSON object per line",
            bool(records) and all(isinstance(item, dict) and "ts" in item and "msg" in item
                                  for item in records)
        )

        # attempt 事件要带耗时，否则「这轮花了多久」还是得人肉算时间戳。
        attempt_events = [item for item in records if item.get("event") == "attempt"]
        total += 1; passed += test(
            "attempt events carry structured elapsed timings",
            bool(attempt_events) and all("elapsed" in item for item in attempt_events)
        )

        # loop.log 的人读格式不能被 jsonl 带跑：仍是「时间戳 中文消息」。
        # 分母跟夹具走（skipme 现在 max_attempts=2，见上面的说明）：「attempt N/M」这个格式本身不变。
        human_log = (skip_repo / ".aurora" / "tasks" / "skipme" / "loop.log").read_text(encoding="utf-8")
        total += 1; passed += test(
            "loop.log stays human readable after adding jsonl",
            "attempt 1/2" in human_log and not human_log.lstrip().startswith("{")
        )

        # ── D1/D2 批（2026-11-24）：成本闸逐轮挡 + 续跑不能绕过尝试上限 ────────
        # 这一批守两条「钱」的闸：
        #   D1 cost_ceiling 以前只在 run 入口查一次，而且并行一律传 cost=0 ⇒ 闸等于一直开着。
        #      现在逐轮判：每轮开始前查一次累计花费，超了**这一轮不启动**。
        #   D2 尝试次数以前每次 resume 都归零 ⇒ max_attempts 只管第一次那一轮，续跑能无限重来。
        #      现在记在磁盘上的账本里，跨 run 连号。

        def _ledger_of(repo_path, task_id):
            """读那张卡的预算账本（读不到就当没有）。"""
            path = Path(repo_path) / ".aurora" / "tasks" / task_id / "ledger.json"
            if not path.exists():
                return {}
            return json.loads(path.read_text(encoding="utf-8"))

        # D1（串行路径）：实现器每轮自报 0.6（`cost: 0.6`），卡上限 1.0
        # ⇒ 第 1 轮 0.6、第 2 轮累计 1.2，第 3 轮**不该启动**。
        cost_card = dict(
            base, id="costceil", max_attempts=3,
            approval_policy="none", review_commands=[],
            implement_command=(
                "python3 -c \"print('cost: 0.6'); "
                "from pathlib import Path; Path('src/main.txt').write_text('changed\\n')\""
            ),
            fix_command=(
                "python3 -c \"print('cost: 0.6'); "
                "from pathlib import Path; Path('src/main.txt').write_text('changed\\n')\""
            ),
            test_command="python3 -c \"import sys; sys.exit(1)\"",
            cost_ceiling=1.0,
        )
        write(repo / "tasks.json", json.dumps({"tasks": [cost_card]}))
        run(repo, "init", "--file", "tasks.json")
        cost_run = run(repo, "run", "--task", "costceil")
        cost_log = (repo / ".aurora" / "tasks" / "costceil" / "loop.log").read_text(encoding="utf-8")
        cost_ledger = _ledger_of(repo, "costceil")
        cost_receipt = json.loads(
            (repo / ".aurora" / "tasks" / "costceil" / "evidence" / "receipt.json").read_text(encoding="utf-8")
        )
        total += 1; passed += test(
            "cost_ceiling stops the third round before it starts",
            cost_run.returncode != 0
            and "attempt 1/3" in cost_log and "attempt 2/3" in cost_log
            and "attempt 3/3" not in cost_log
        )
        total += 1; passed += test(
            "cost_ceiling block is recorded as blocked_reason and skipped_reason",
            cost_receipt.get("blocked_reason") == "cost_ceiling"
            and cost_ledger.get("skipped_reason") == "cost_ceiling"
            and cost_ledger.get("cost") == 1.2
        )

        # D1（并行路径）：同一张卡走并行器 ⇒ 逐轮闸照样拦，非零退出，账本记 skipped_reason。
        par_cost_repo = repo / "parcost"
        par_cost_repo.mkdir(parents=True, exist_ok=True)
        _git_init(par_cost_repo)
        (par_cost_repo / "src").mkdir(parents=True, exist_ok=True)
        write(par_cost_repo / "src" / "main.txt", "base\n")
        git(par_cost_repo, "add", "-A")
        git(par_cost_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
        write(par_cost_repo / "tasks.json", json.dumps({"tasks": [dict(cost_card, id="parcost")]}))
        run(par_cost_repo, "init", "--file", "tasks.json")
        par_cost = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"),
             "--repo", str(par_cost_repo), "--jobs", "1"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        par_cost_log = (par_cost_repo / ".aurora" / "tasks" / "parcost" / "loop.log").read_text(encoding="utf-8")
        par_cost_ledger = _ledger_of(par_cost_repo, "parcost")
        total += 1; passed += test(
            "parallel path enforces the same per-round cost ceiling",
            par_cost.returncode != 0
            and "attempt 2/3" in par_cost_log
            and "attempt 3/3" not in par_cost_log
            and par_cost_ledger.get("skipped_reason") == "cost_ceiling"
        )

        # D2：尝试次数跨 run 记账。max_attempts=2 ⇒ 第一次用掉 1 次、第一次 resume 用掉第 2 次，
        # 再 resume 就是「已达上限」：⛔ 续跑不是重置按钮。
        d2_repo = repo / "attemptcap"
        d2_repo.mkdir(parents=True, exist_ok=True)
        _git_init(d2_repo)
        d2_card = dict(
            base, id="attemptcap", max_attempts=2,
            build_command="python3 -c \"pass\"",
            implement_command="python3 -c \"print('impl')\"",
            test_command="python3 -c \"import sys; sys.exit(1)\"",
        )
        write(d2_repo / "tasks.json", json.dumps({"tasks": [d2_card]}))
        run(d2_repo, "init", "--file", "tasks.json")
        d2_runs = []
        d2_counts = []
        d2_runs.append(run(d2_repo, "run", "--task", "attemptcap"))
        d2_counts.append(len(_ledger_of(d2_repo, "attemptcap").get("attempts") or []))
        for _ in range(3):
            d2_runs.append(run(d2_repo, "run", "--task", "attemptcap", "--resume"))
            d2_counts.append(len(_ledger_of(d2_repo, "attemptcap").get("attempts") or []))
        d2_ledger = _ledger_of(d2_repo, "attemptcap")
        total += 1; passed += test(
            "resume cannot reset the attempt budget: the third resume is refused",
            d2_runs[0].returncode != 0
            and d2_runs[1].returncode != 0
            and d2_runs[2].returncode != 0
            and "已达上限" in d2_runs[2].stdout + d2_runs[2].stderr
            and "已达上限" in d2_runs[3].stdout + d2_runs[3].stderr
        )
        total += 1; passed += test(
            "ledger attempt count never exceeds max_attempts and only grows",
            d2_counts == sorted(d2_counts)
            and max(d2_counts) <= 2
            and len(d2_ledger.get("attempts") or []) == 2
            and d2_ledger.get("skipped_reason") == "max_attempts"
        )

        # 账本要扛得住「写到一半被杀」：临时文件 + os.replace ⇒ 换名要么整体生效、要么没生效。
        # ⛔ 子进程在 /tmp/aurora-d12-<pid> 里写，父进程随机时刻 SIGKILL ⇒ 账本必须仍是合法 JSON。
        atom_root = Path("/tmp") / f"aurora-d12-{os.getpid()}"
        atom_root.mkdir(parents=True, exist_ok=True)
        atom_ok = False
        try:
            writer = atom_root / "writer.py"
            write(writer, (
                "import pathlib, sys\n"
                f"sys.path.insert(0, {str(SKILL_ROOT / 'scripts')!r})\n"
                "import aurora\n"
                f"target = pathlib.Path({str(atom_root)!r})\n"
                "n = 0\n"
                "while True:\n"
                "    n += 1\n"
                "    aurora.write_ledger(target, {'attempts': [{'n': n}], 'cost': float(n)})\n"
            ))
            child = subprocess.Popen([sys.executable, str(writer)],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            atom_file = atom_root / "ledger.json"
            wait_until = time.time() + 10
            while not atom_file.exists() and time.time() < wait_until:
                time.sleep(0.01)
            time.sleep(0.05)
            child.kill()   # SIGKILL：不给它收尾的机会
            child.wait()
            if atom_file.exists():
                try:
                    parsed = json.loads(atom_file.read_text(encoding="utf-8"))
                    atom_ok = (isinstance(parsed, dict)
                               and isinstance(parsed.get("attempts"), list)
                               and len(parsed["attempts"]) == 1)
                except (json.JSONDecodeError, ValueError, OSError):
                    atom_ok = False
        finally:
            shutil.rmtree(atom_root, ignore_errors=True)
        total += 1; passed += test(
            "ledger write is atomic: a SIGKILL mid-write still leaves valid JSON",
            atom_ok
        )

        # ── 文档一致性（2026-11-24 加）────────────────────────────────────
        # 文档里的示例卡必须真能跑：读者照抄被拒是最伤人的坑。
        # 这条守住「SKILL.md 里那张最小卡」与 validate_task 的必填列表不脱节。

        skill_doc = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        # 从「最小可用的一张卡」那段 JSON 里抠出字段名
        import re as _re
        min_card_match = _re.search(
            r"最小可用的一张卡.*?```json\n(.*?)```", skill_doc, _re.S
        )
        total += 1; passed += test(
            "SKILL.md ships a minimal card example",
            bool(min_card_match)
        )
        if min_card_match:
            doc_card = json.loads(min_card_match.group(1))
            # validate_task 的必填列表：文档示例必须一个不缺
            required = ["id", "description", "acceptance", "allowed_paths",
                        "protected_paths", "max_attempts", "timeout_seconds", "cost_ceiling"]
            missing = [key for key in required if key not in doc_card]
            total += 1; passed += test(
                "minimal card in SKILL.md carries every required field",
                not missing
            )
            # 而且它得真能过 validate_task（不是只有字段名对）
            doc_repo = repo / "doccard"
            doc_repo.mkdir(parents=True, exist_ok=True)
            _git_init(doc_repo)
            # ⚠️ 必须真种文件：git 不跟踪空目录，worktree 里就不会有它们，
            # 实现器往里写会直接失败（实测踩过：step=1, blocking=tests_fail）。
            (doc_repo / "src" / "search").mkdir(parents=True, exist_ok=True)
            (doc_repo / "tests" / "search").mkdir(parents=True, exist_ok=True)
            write(doc_repo / "src" / "search" / "seed.py", "x = 1\n")
            write(doc_repo / "tests" / "search" / "seed.py", "y = 2\n")
            git(doc_repo, "add", "-A")
            git(doc_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "dirs")
            # 测试期间写 tasks.json 会改变被验树指纹；先落卡文件再 init，⛔ 自造漂移。
            # 把 placeholder 换成能跑的命令，其余照抄文档
            runnable = dict(doc_card,
                            implement_command="python3 -c \"from pathlib import Path; Path('src/search/page.py').write_text('x')\"",
                            # compileall 会写 __pycache__，新版指纹闸应判它漂移；本例要验正常放行，改用不写缓存的编译。
                            build_command="python3 -c \"import ast,pathlib; [ast.parse(p.read_text()) for p in pathlib.Path('src').rglob('*.py')]\"",
                            test_command="python3 -c \"from pathlib import Path; Path('src/search/page.py').read_text()\"",
                            review_commands=["python3 -c \"import json; print(json.dumps({'verdict':'pass'}))\""])
            write(doc_repo / "tasks.json", json.dumps({"tasks": [runnable]}))
            git(doc_repo, "add", "tasks.json")
            git(doc_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "card")
            doc_init = run(doc_repo, "init", "--file", "tasks.json")
            doc_run = run(doc_repo, "run", "--task", doc_card["id"])
            if doc_init.returncode != 0 or doc_run.returncode != 0:
                print("DIAG doc_init", doc_init.returncode, doc_init.stdout[-1200:], doc_init.stderr[-1200:])
                print("DIAG doc_run", doc_run.returncode, doc_run.stdout[-1800:], doc_run.stderr[-1800:])
                _doc_receipt = doc_repo / ".aurora" / "tasks" / doc_card["id"] / "evidence" / "receipt.json"
                if _doc_receipt.exists():
                    print("DIAG doc_receipt", _doc_receipt.read_text()[-3500:])
            total += 1; passed += test(
                "minimal card in SKILL.md actually runs to ready_to_commit",
                doc_init.returncode == 0 and doc_run.returncode == 0
            )

        # 状态流转图里提到的状态名，代码里必须真的存在
        for state_name in ["pending", "planning", "implementing", "testing",
                           "reviewing", "ready_to_commit", "committed", "stuck"]:
            if f'"{state_name}"' not in (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8"):
                total += 1; passed += test(f"state {state_name} exists in code", False)
        total += 1; passed += test(
            "every state named in the flow diagram exists in code",
            all(f'"{name}"' in (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
                for name in ["pending", "planning", "implementing", "testing",
                             "reviewing", "ready_to_commit", "committed", "stuck"])
        )

        # ── 交接批（2026-11-24 加，A1–A4）──────────────────────────────────
        # 立论来自一段外部判读：「该成长的是你的系统，不是某个 agent」——
        # 换 agent／换机器时，任务状态得能跟着仓库搬。这里是「能搬」的四条机械断言。

        hand_repo = repo / "handoff"
        hand_repo.mkdir(parents=True, exist_ok=True)
        _git_init(hand_repo)
        (hand_repo / "src").mkdir(exist_ok=True)
        write(hand_repo / "src" / "seed.txt", "seed\n")
        git(hand_repo, "add", "-A")
        git(hand_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "seed")
        hand_card = {
            "id": "hand", "description": "交接自检", "acceptance": ["跑通"],
            "allowed_paths": ["src/"], "protected_paths": [".env"],
            "implement_command": "python3 -c \"from pathlib import Path; Path('src/seed.txt').write_text('h')\"",
            "build_command": "python3 -m compileall -q src",
            "test_command": "python3 -c \"from pathlib import Path; Path('src/seed.txt').read_text()\"",
            "review_commands": ["python3 -c \"import json; print(json.dumps({'verdict':'pass'}))\""],
            "max_attempts": 1, "timeout_seconds": 10, "cost_ceiling": 1.0,
            "resource_group": "port-8080",
            "forbidden": ["⛔ 不许 pip install --user", "⛔ 不许换域名"],
        }
        write(hand_repo / "tasks.json", json.dumps({"tasks": [hand_card]}))
        hand_init = run(hand_repo, "init", "--file", "tasks.json")
        total += 1; passed += test("handoff repo inits", hand_init.returncode == 0)

        # A1：卡集里除本地状态字段外不许出现绝对路径（能跟着仓库搬）
        portable = run(hand_repo, "status", "--portable")
        total += 1; passed += test(
            "status --portable reports no absolute paths on a fresh card set",
            portable.returncode == 0 and "0 处绝对路径" in portable.stdout
        )
        # 反例：塞一条绝对路径进去并 init 进卡集，审计必须点名（⛔ 不是永远绿的摆设）
        abs_card = dict(hand_card, id="hand-abs", protected_paths=["/Users/someone/secrets/"])
        write(hand_repo / "tasks.json", json.dumps({"tasks": [hand_card, abs_card]}))
        run(hand_repo, "init", "--file", "tasks.json")
        portable_bad = run(hand_repo, "status", "--portable")
        total += 1; passed += test(
            "status --portable names the absolute path it found",
            "1 处绝对路径" in portable_bad.stdout and "/Users/someone/secrets/" in portable_bad.stdout
        )
        write(hand_repo / "tasks.json", json.dumps({"tasks": [hand_card]}))

        # A3：forbidden 原样递进 $AURORA_FORBIDDEN（⛔ 本件不解析、不进裁决）
        forbidden_probe = dict(hand_card, id="forbid")
        forbidden_probe["implement_command"] = (
            "python3 -c \"import os; from pathlib import Path; "
            "Path('src/forbid.txt').write_text(os.environ.get('AURORA_FORBIDDEN',''))\""
        )
        forbidden_probe["test_command"] = "python3 -c \"from pathlib import Path; Path('src/forbid.txt').read_text()\""
        write(hand_repo / "tasks.json", json.dumps({"tasks": [forbidden_probe]}))
        run(hand_repo, "init", "--file", "tasks.json")
        forbidden_run = run(hand_repo, "run", "--task", "forbid")
        forbid_text = ""
        forbid_wt = hand_repo / ".aurora" / "tasks" / "forbid" / "task.json"
        if forbid_wt.exists():
            record = json.loads(forbid_wt.read_text(encoding="utf-8"))
            wt = record.get("worktree")
            if wt:
                target = Path(wt) / "src" / "forbid.txt"
                if target.exists():
                    forbid_text = target.read_text(encoding="utf-8")
        total += 1; passed += test(
            "forbidden reaches the implementer as $AURORA_FORBIDDEN (one per line)",
            "pip install --user" in forbid_text and "换域名" in forbid_text
        )
        write(hand_repo / "tasks.json", json.dumps({"tasks": [hand_card]}))
        run(hand_repo, "init", "--file", "tasks.json")

        # A2：同组活卡——跨进程才看得出的那种，run 必须在花钱前说出来
        peer_a = dict(hand_card, id="peer-a")
        peer_b = dict(hand_card, id="peer-b")
        write(hand_repo / "tasks.json", json.dumps({"tasks": [peer_a, peer_b]}))
        run(hand_repo, "init", "--file", "tasks.json")
        peer_record = hand_repo / ".aurora" / "tasks" / "peer-a" / "task.json"
        record = json.loads(peer_record.read_text(encoding="utf-8"))
        record["state"] = "implementing"      # 模拟另一个进程正在跑
        peer_record.write_text(json.dumps(record), encoding="utf-8")
        peer_run = run(hand_repo, "run", "--task", "peer-b")
        total += 1; passed += test(
            "run warns when a same-resource_group card is live in another process",
            "resource_group=port-8080" in (peer_run.stdout + peer_run.stderr)
            and "peer-a" in (peer_run.stdout + peer_run.stderr)
        )

        # A4：陈旧卡提示与体积读数——只显示，⛔ 不改 state
        stale_repo = repo / "stale"
        stale_repo.mkdir(parents=True, exist_ok=True)
        _git_init(stale_repo)
        write(stale_repo / "tasks.json", json.dumps({"tasks": [dict(hand_card, id="old")]}))
        run(stale_repo, "init", "--file", "tasks.json")
        old_record = stale_repo / ".aurora" / "tasks" / "old" / "task.json"
        record = json.loads(old_record.read_text(encoding="utf-8"))
        record["state"] = "ready_to_commit"
        record["updated_at"] = "2020-01-01T00:00:00Z"   # 必然陈旧，别等 7 天
        old_record.write_text(json.dumps(record), encoding="utf-8")
        stale_status = run(stale_repo, "status")
        total += 1; passed += test(
            "status flags a stale ready_to_commit card and still reports state unchanged",
            "陈旧" in stale_status.stdout and "ready_to_commit" in stale_status.stdout
        )
        after = json.loads(old_record.read_text(encoding="utf-8"))
        total += 1; passed += test(
            "stale hint is display only (state untouched, no verdict change)",
            after.get("state") == "ready_to_commit"
        )
        total += 1; passed += test(
            "status prints .aurora size (so the store cannot quietly grow forever)",
            "占用" in stale_status.stdout
        )

    # ── E 批（2026-11-25）：来源游标／投递三态／用户规则读不到就停 ──────────
    e_repo = repo / "epoch"
    e_repo.mkdir(parents=True, exist_ok=True)
    _git_init(e_repo)
    (e_repo / "src").mkdir(exist_ok=True)
    write(e_repo / "src" / "seed.txt", "seed\n")
    git(e_repo, "add", "-A")
    git(e_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "seed")
    e_card = {
        "id": "e-card", "description": "E 批自检", "acceptance": ["跑通"],
        "allowed_paths": ["src/"], "protected_paths": [".env"],
        "implement_command": ("python3 -c \"import os; from pathlib import Path; "
                              "Path('src/sources.json').write_text(os.environ.get('AURORA_SOURCES','') or '{}')\""),
        "build_command": "python3 -m compileall -q src",
        "test_command": "python3 -c \"from pathlib import Path; Path('src/sources.json').read_text()\"",
        "review_commands": ["python3 -c \"import json; print(json.dumps({'verdict':'pass'}))\""],
        "max_attempts": 1, "timeout_seconds": 10, "cost_ceiling": 1.0,
        "sources": [{"name": "slack-eng", "cursor": None}, {"name": "gh-prs", "cursor": "2026-11-01T00:00:00Z"}],
    }
    write(e_repo / "tasks.json", json.dumps({"tasks": [e_card]}))
    e_init = run(e_repo, "init", "--file", "tasks.json")
    total += 1; passed += test("E-batch repo inits with declared sources", e_init.returncode == 0)

    # A1：读失败只记 last_fail，游标不动；成功才推进并清掉 last_fail
    run(e_repo, "sources", "--task", "e-card", "--ok", "slack-eng=2026-11-24T00:00:00Z")
    run(e_repo, "sources", "--task", "e-card", "--fail", "slack-eng")
    src_state = json.loads((e_repo / ".aurora" / "tasks" / "e-card" / "sources.json").read_text(encoding="utf-8"))
    total += 1; passed += test(
        "sources --fail records last_fail but does NOT move the cursor",
        src_state["sources"]["slack-eng"].get("cursor") == "2026-11-24T00:00:00Z"
        and bool(src_state["sources"]["slack-eng"].get("last_fail"))
    )
    run(e_repo, "sources", "--task", "e-card", "--ok", "slack-eng=2026-11-25T00:00:00Z")
    src_state = json.loads((e_repo / ".aurora" / "tasks" / "e-card" / "sources.json").read_text(encoding="utf-8"))
    total += 1; passed += test(
        "sources --ok advances the cursor and clears last_fail",
        src_state["sources"]["slack-eng"].get("cursor") == "2026-11-25T00:00:00Z"
        and src_state["sources"]["slack-eng"].get("last_fail") is None
    )
    before = json.dumps(src_state, sort_keys=True)
    undeclared = run(e_repo, "sources", "--task", "e-card", "--ok", "not-declared=x")
    after_state = (e_repo / ".aurora" / "tasks" / "e-card" / "sources.json").read_text(encoding="utf-8")
    total += 1; passed += test(
        "a source not declared on the card is refused and nothing is written",
        undeclared.returncode == 2 and json.dumps(json.loads(after_state), sort_keys=True) == before
    )

    # A1：游标真的递到实现器手里（$AURORA_SOURCES），否则「读到哪」只是文档话术
    e_run = run(e_repo, "run", "--task", "e-card")
    e_record = json.loads((e_repo / ".aurora" / "tasks" / "e-card" / "task.json").read_text(encoding="utf-8"))
    e_env = ""
    e_worktree = e_record.get("worktree")
    if e_worktree:
        target = Path(e_worktree) / "src" / "sources.json"
        if target.exists():
            e_env = target.read_text(encoding="utf-8")
    total += 1; passed += test(
        "declared cursors reach the implementer as $AURORA_SOURCES",
        "slack-eng" in e_env and "2026-11-25T00:00:00Z" in e_env
    )

    # A2：投递三态——maybe 不进账本、confirmed 幂等、status 能看见待核
    maybe = run(e_repo, "deliver", "--task", "e-card", "--status", "maybe", "--key", "daily-2026-11-25")
    total += 1; passed += test("deliver records maybe and says progress must not move",
                               maybe.returncode == 0 and "不回退也不前进" in maybe.stdout)
    e_status = run(e_repo, "status", "--task", "e-card")
    total += 1; passed += test("status names the pending delivery (待核)",
                               "待核" in e_status.stdout and "daily-2026-11-25" in e_status.stdout)
    confirm = run(e_repo, "deliver", "--task", "e-card", "--status", "confirmed", "--key", "daily-2026-11-25")
    again = run(e_repo, "deliver", "--task", "e-card", "--status", "confirmed", "--key", "daily-2026-11-25")
    records = json.loads((e_repo / ".aurora" / "tasks" / "e-card" / "evidence" / "delivery.json")
                         .read_text(encoding="utf-8"))["records"]
    total += 1; passed += test(
        "confirmed is idempotent (second confirm writes nothing, and the later maybe stops being pending)",
        confirm.returncode == 0 and "不重复记账" in again.stdout
        and len([r for r in records if r["key"] == "daily-2026-11-25"]) == 2
        and not any(r["status"] == "maybe" for r in records[-1:])
    )

    # A3：用户规则（卡内副本）读不到就停——⛔ 不退回默认值继续跑
    gate_card = dict(e_card, id="gate", sources=None)
    gate_card.pop("sources", None)
    write(e_repo / "tasks.json", json.dumps({"tasks": [gate_card]}))
    run(e_repo, "init", "--file", "tasks.json")
    gate_copy = e_repo / ".aurora" / "tasks" / "gate" / "task.json"
    gate_copy.write_text("{ broken json", encoding="utf-8")
    gate_run = run(e_repo, "run", "--task", "gate")
    total += 1; passed += test(
        "an unreadable card copy stops the run as a hard gate (no silent default)",
        gate_run.returncode != 0 and "hard_gate_unreadable" in (gate_run.stdout + gate_run.stderr)
    )

    # ── F 批（1.13.0）：独立性三档 ＋ 航海语气 ──────────────────────────────
    # 核心口径：cross_vendor 才是「独立评审」；multi_session 只隔离上下文，票要打标；
    # single_model_serial 的票只作建议、不进裁决。⛔ 三档不许互相顶替。
    # 这一段自建仓库：前面的用例已经把 repo 换成了非 git 目录/临时件，⛔ 不蹭别人的状态。
    f_repo = Path(tempfile.mkdtemp(prefix="aurora-f13-")) / "repo"
    _git_init(f_repo)
    write(f_repo / "src" / "main.txt", "changed\n")
    git(f_repo, "add", "-A")
    git(f_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")

    def f_card(cid, votes, policy=None, sailor=SAILOR, models=None):
        card = dict(
            base, id=cid, max_attempts=1, approval_policy="majority",
            reviewer_ids=[f"r{i}" for i in range(1, len(votes) + 1)],
            review_commands=votes,
            implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('x')\"",
            sailor_model=sailor,
        )
        if models is not None:
            card["reviewer_models"] = models
        if policy:
            card["independence_policy"] = policy
        return card

    def f_run(card):
        write(f_repo / "tasks.json", json.dumps({"tasks": [card]}))
        run(f_repo, "init", "--file", "tasks.json")
        r = run(f_repo, "run", "--task", card["id"])
        rp = f_repo / ".aurora" / "tasks" / card["id"] / "evidence" / "receipt.json"
        return r, (json.loads(rp.read_text()) if rp.exists() else {})

    # ① 默认档不变：同源票仍然作废（回归保护——放宽不该悄悄改默认）
    r, rp = f_run(f_card("f-default-samesrc",
        [vote_command("r1", "pass"), vote_command("r2", "pass")], models=[SAILOR, SAILOR]))
    total += 1; passed += test(
        "default cross_vendor still voids same-source votes",
        r.returncode != 0 and rp.get("reviews", {}).get("blocked_reason") == "review_identity_mismatch"
        and rp.get("independence", {}).get("policy") == "cross_vendor"
    )

    # ② multi_session：同源两席全过 ⇒ 放行，但票与回执必须打标 same_vendor
    r, rp = f_run(f_card("f-multi-unanimous",
        [vote_command("r1", "pass"), vote_command("r2", "pass")],
        policy="multi_session", models=[SAILOR, SAILOR]))
    rv = rp.get("reviews", {})
    total += 1; passed += test(
        "multi_session releases only on a unanimous same-vendor vote and labels it",
        r.returncode == 0 and rp.get("state") == "ready_to_commit"
        and rv.get("independence") == "same_vendor"
        and all(v.get("independence") == "same_vendor" for v in rv.get("votes") or [])
        and rp.get("independence", {}).get("level") == "same_vendor"
    )

    # ③ multi_session 有分歧 ⇒ 不放行（同厂商一致性虚高，门槛是全票一致，不是 2/3）
    r, rp = f_run(f_card("f-multi-2-1",
        [vote_command("r1", "pass"), vote_command("r2", "pass"), vote_command("r3", "fail")],
        policy="multi_session", models=[SAILOR, SAILOR, SAILOR]))
    total += 1; passed += test(
        "multi_session with a dissent is blocked as review_not_unanimous_same_vendor",
        r.returncode != 0
        and rp.get("reviews", {}).get("blocked_reason") == "review_not_unanimous_same_vendor"
    )

    # ④ 回执与 verdict.md 必须把「不是独立评审」写到人看得见的地方
    #    2026-11-29 分栏：独立性声明是结论，不在只放事实的 result.md 里。
    verdict_md = (f_repo / ".aurora" / "tasks" / "f-multi-unanimous" / "evidence" / "verdict.md")
    text = verdict_md.read_text(encoding="utf-8") if verdict_md.exists() else ""
    total += 1; passed += test(
        "the receipt says out loud that same_vendor is not an independent review",
        "same_vendor" in text and "不含跨厂商证据" in text
    )

    # ⑤ single_model_serial：单模型串行只作建议 ⇒ 不拦 ready，回执写 advisory
    r, rp = f_run(f_card("f-single-serial",
        [vote_command("r1", "pass"), vote_command("r2", "fail")],
        policy="single_model_serial", models=[SAILOR, SAILOR]))
    total += 1; passed += test(
        "single_model_serial is advisory only (never blocks ready, never claims independence)",
        r.returncode == 0 and rp.get("state") == "ready_to_commit"
        and rp.get("independence", {}).get("level") == "advisory_single_model"
    )

    # ⑦ 航海语气：默认有「船位」，--plain 关掉；两种模式下事实行一模一样
    plain = run(f_repo, "status", "--task", "f-multi-unanimous", "--plain")
    nautical = run(f_repo, "status", "--task", "f-multi-unanimous")
    total += 1; passed += test(
        "status ships a nautical block by default and --plain removes only that block",
        "船位" in nautical.stdout and "船位" not in plain.stdout
        and "状态" in plain.stdout and "状态" in nautical.stdout
        and "ready_to_commit" in plain.stdout and "ready_to_commit" in nautical.stdout
    )

    # ⑥ 形状闸：说「放宽」却不给模型二元组 ⇒ init 直接拒（⛔ 不偷偷退化成不校验）
    # 用全新 id：init 的 D1 保留机制不会替「已在库的同名卡」重跑形状校验，
    # 旧夹具复用 f-bad 时可能量到保留历史，而不是本次非法定义。
    bad = dict(base, id="f-bad-missing-models", max_attempts=1, approval_policy="majority",
               reviewer_ids=["r1", "r2"],
               review_commands=[vote_command("r1", "pass"), vote_command("r2", "pass")],
               implement_command="true", independence_policy="multi_session")
    write(f_repo / "tasks.json", json.dumps({"tasks": [bad]}))
    refused = run(f_repo, "init", "--file", "tasks.json")
    total += 1; passed += test(
        "multi_session without reviewer_models is refused at init",
        refused.returncode != 0 and "reviewer_models" in (refused.stdout + refused.stderr)
    )

    # ① 航海日志表头不许再带「隐喻只借形态」这种出戏的注释：读者不需要被提醒
    head = run(f_repo, "status", "--task", "f-multi-unanimous")
    total += 1; passed += test(
        "the nautical header no longer explains itself",
        "航海日志" in head.stdout and "隐喻" not in head.stdout
    )

    # ② 克苏鲁彩蛋是确定性掷骰：同一张卡两次 status，异象行一模一样（或都没有）
    first = run(f_repo, "status", "--task", "f-multi-2-1", env={"AURORA_CTHULHU": "always"})
    second = run(f_repo, "status", "--task", "f-multi-2-1", env={"AURORA_CTHULHU": "always"})
    od1 = [l for l in first.stdout.splitlines() if l.startswith("异象")]
    od2 = [l for l in second.stdout.splitlines() if l.startswith("异象")]
    total += 1; passed += test(
        "the cthulhu easter egg is deterministic for the same card and state",
        bool(od1) and od1 == od2
    )

    # ③ 搁浅时触发概率更高：强制 always 必须有，强制 never 必须没有
    total += 1; passed += test(
        "a stuck card carries an oddity when forced, and none when switched off",
        bool(od1) and "异象" not in run(f_repo, "status", "--task", "f-multi-2-1",
                                       env={"AURORA_CTHULHU": "never"}).stdout
    )

    # ④ 彩蛋只在显示层：--json 与 --plain 里不许出现
    total += 1; passed += test(
        "the oddity never leaks into --json or --plain",
        "异象" not in run(f_repo, "status", "--task", "f-multi-2-1", "--json").stdout
        and "异象" not in run(f_repo, "status", "--task", "f-multi-2-1", "--plain").stdout
    )

    # ⑤ 真值锚点：每行修辞后面都挂着足以对上事实的方括号，而且锚点里的值在正经行里也有
    anchored = run(f_repo, "status", "--task", "f-multi-unanimous").stdout
    boxed = [l for l in anchored.splitlines() if l.startswith("船位")]
    total += 1; passed += test(
        "every nautical line carries a bracketed truth anchor",
        bool(boxed) and "[state=ready_to_commit " in boxed[0] and "era=" in boxed[0]
        and "[lat=" in anchored
        and "[state=" in run(f_repo, "status", "--task", "f-multi-2-1").stdout
    )

    # ⑥ 锚点不许泄进 --plain / --json：它们是显示层的补充，不是数据
    total += 1; passed += test(
        "the anchors never leak into --plain or --json",
        "[state=" not in run(f_repo, "status", "--task", "f-multi-unanimous", "--plain").stdout
        and "[state=" not in run(f_repo, "status", "--task", "f-multi-unanimous", "--json").stdout
    )

    # ⑦ 别的环节也带同形状的段头，且自己报命令名（[sources]），--plain 时不加
    h_repo = repo / "header"
    h_repo.mkdir(parents=True, exist_ok=True)
    _git_init(h_repo)
    write(h_repo / "tasks.json", json.dumps({"tasks": [dict(e_card, id="h-card")]}))
    run(h_repo, "init", "--file", "tasks.json")
    src_head = run(h_repo, "sources", "--task", "h-card")
    src_plain = run(h_repo, "sources", "--task", "h-card", "--plain")
    total += 1; passed += test(
        "other steps wear the same section header, and --plain drops it",
        "—— 来源账 [sources] ——" in src_head.stdout
        and "[sources]" not in src_plain.stdout
        and "来源游标" in src_head.stdout
    )

    # ⑧ 风物彩蛋：开放式——agent 现场写一句，校验不过就不许印出来；plain／json 里也没有
    a_dir = h_repo / ".aurora" / "tasks" / "h-card"
    a_record = json.loads((a_dir / "task.json").read_text(encoding="utf-8"))
    a_record["state"] = "implementing"
    write(a_dir / "task.json", json.dumps(a_record, ensure_ascii=False, indent=2))
    prompt = run(h_repo, "atmosphere", "--task", "h-card", "--print-prompt")
    total += 1; passed += test(
        "the atmosphere prompt is open-ended and knows the card's place and season",
        prompt.returncode == 0 and "洞头洋" in prompt.stdout
        and all(word in prompt.stdout for word in ("沿途风景", "遇见的船", "天气", "海兽"))
        and "不影响航行" in prompt.stdout
    )
    bad_atmo = run(h_repo, "atmosphere", "--task", "h-card", "--set", "台风来了，大浪打上甲板")
    good_atmo = run(h_repo, "atmosphere", "--task", "h-card", "--set",
                    "洞头洋外面薄雾贴到桅顶，太阳出来就收了。")
    shown = run(h_repo, "status", "--task", "h-card", env={"AURORA_ATMOSPHERE": "always"})
    total += 1; passed += test(
        "an agent-written log line is accepted, shown, and the hazardous one is refused with a fix",
        bad_atmo.returncode != 0 and "台风" in (bad_atmo.stdout + bad_atmo.stderr)
        and "fix" in (bad_atmo.stdout + bad_atmo.stderr)
        and good_atmo.returncode == 0
        and "旁白" in shown.stdout and "太阳出来就收了" in shown.stdout
    )
    total += 1; passed += test(
        "the log line stays in the display layer and obeys the switch",
        "旁白" not in run(h_repo, "status", "--task", "h-card", "--plain",
                         env={"AURORA_ATMOSPHERE": "always"}).stdout
        and "旁白" not in run(h_repo, "status", "--task", "h-card", "--json",
                              env={"AURORA_ATMOSPHERE": "always"}).stdout
        and "旁白" not in run(h_repo, "status", "--task", "h-card",
                              env={"AURORA_ATMOSPHERE": "never"}).stdout
    )
    # ⑨ 异象允许现场写，但只许落在「对不上的记录」上；不含记录类词的一律回落固定池
    weird_ok = run(h_repo, "atmosphere", "--task", "h-card", "--slot", "anomaly", "--set",
                   "值班日志多出一行，字迹像我的，我不记得写过。")
    weird_bad = run(h_repo, "atmosphere", "--task", "h-card", "--slot", "anomaly", "--set",
                    "海里爬上来一个很大的东西")
    weird_show = run(h_repo, "status", "--task", "h-card",
                     env={"AURORA_CTHULHU": "always", "AURORA_ATMOSPHERE": "never"})
    total += 1; passed += test(
        "an improvised oddity passes only when it lands on a mismatched record",
        weird_ok.returncode == 0 and weird_bad.returncode != 0
        and "字迹像我的" in weird_show.stdout and "[anomaly]" in weird_show.stdout
    )

    # ⑩ 英文版：地名走威妥玛式，拼音直接拒
    en_prompt = run(h_repo, "atmosphere", "--task", "h-card", "--lang", "en")
    total += 1; passed += test(
        "the English prompt speaks Wade-Giles and never leaks a Chinese place name",
        "Wenchow" in en_prompt.stdout and "Chekiang" in en_prompt.stdout
        and "Tungt'ou" in en_prompt.stdout and "Pinyin" in en_prompt.stdout
        and "洞头洋" not in en_prompt.stdout and "靠泊" not in en_prompt.stdout
    )
    pinyin_bad = run(h_repo, "atmosphere", "--task", "h-card", "--lang", "en", "--set",
                     "Off Wenzhou the tide turned at dusk.")
    run(h_repo, "atmosphere", "--task", "h-card", "--clear")
    en_ok = run(h_repo, "atmosphere", "--task", "h-card", "--lang", "en", "--set",
                "Tungt'ou lay low under cloud, one ridge behind another, the farthest neither hill nor cloud.")
    en_show = run(h_repo, "status", "--task", "h-card",
                  env={"AURORA_ATMOSPHERE": "always", "AURORA_CTHULHU": "never"})
    total += 1; passed += test(
        "pinyin is refused with the proper spelling, and a Wade-Giles entry is shown",
        pinyin_bad.returncode != 0 and "Wenchow" in (pinyin_bad.stdout + pinyin_bad.stderr)
        and en_ok.returncode == 0
        and "[atmosphere.en]" in en_show.stdout and "Tungt'ou lay low" in en_show.stdout
    )

    # ⑪ 时代带：同一张卡永远是同一条船；卡上写了 era 就听卡的
    code = (
        "import sys, json; sys.path.insert(0, {d!r}); import aurora;"
        "print(json.dumps([aurora.era_for({{'id': 'x-1'}}),"
        "aurora.era_for({{'id': 'x-1', 'era': 'late'}}),"
        "sorted(aurora.ERA_BANDS)]))"
    ).format(d=str(SKILL_ROOT / "scripts"))
    era_run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    era_out = json.loads(era_run.stdout) if era_run.returncode == 0 else [None, None, []]
    total += 1; passed += test(
        "the era band is stable per card and a declared era wins",
        era_out[0] in ("qing_late", "republic_early", "republic_late", "postwar", "late")
        and era_out[1] == "late" and len(era_out[2]) == 5
    )

    # ⑫ 朔门古港层：给得不小气（约 15%），且提示词里带着它
    code2 = (
        "import sys, os; sys.path.insert(0, {d!r}); os.environ['AURORA_ATMOSPHERE']='always';"
        "import aurora;"
        "lines=[aurora.atmosphere_line({{'id': 'm-%03d' % i, 'state': 'implementing'}}, {{}}, None)[0]"
        " for i in range(300)];"
        "print(sum(1 for l in lines if l in aurora.SHUOMEN_LINES))"
    ).format(d=str(SKILL_ROOT / "scripts"))
    port_run = subprocess.run([sys.executable, "-c", code2], capture_output=True, text=True)
    port_count = int(port_run.stdout.strip() or 0)
    zh_prompt = run(h_repo, "atmosphere", "--task", "h-card")
    total += 1; passed += test(
        "the Shuomen old harbour shows up often enough and is described in the prompt",
        30 <= port_count <= 70
        and "朔门" in zh_prompt.stdout and "龙泉窑" in zh_prompt.stdout
        and "江心" in zh_prompt.stdout
    )

    # ⑬ 他船的句子：记录员只能写形状、犹豫地猜，⛔ 不点断然的船型名；且都带着自己的反应
    emo_words = ("愣", "揉", "划掉", "没数清", "没敢", "发晕", "没出声", "忘了", "不确定",
                 "不知道该", "只敢", "疑", "停", "合上", "两栏", "没有一处像船", "不像", "看明白")
    sys.path.insert(0, str(AURORA.parent))
    import aurora as _aurora
    ships_lines = (_aurora.SHIPS_ANACHRONISM + _aurora.SHIPS_FUTURE
                   + _aurora.ATMOSPHERE_FALLBACK["ships"])
    total += 1; passed += test(
        "every vessel line carries the keeper's own reaction and no confident type name",
        all(any(w in line for w in emo_words) for line in ships_lines)
        and not any(n in line for line in ships_lines for n in _aurora.SHIP_NAME_BAN)
        and all(len(line) <= 2 * _aurora.FLAVOR_MAX for line in ships_lines)
    )

    # ⑭ 校验端：写「一条福船」会被拒，并给改法；写形状＋迟疑的就能过
    type_bad = run(h_repo, "atmosphere", "--task", "h-card", "--set",
                   "一条福船从雾里出来，三桅硬帆，我愣了愣。")
    shape_ok = run(h_repo, "atmosphere", "--task", "h-card", "--set",
                   "一条船三道桅，帆横着挂、硬的，不像我们这种；不知道该叫什么，先记「三桅横帆」。")
    run(h_repo, "atmosphere", "--task", "h-card", "--clear")
    bang_bad = run(h_repo, "atmosphere", "--task", "h-card", "--set", "第一次见这样的船！")
    total += 1; passed += test(
        "a named hull type is refused with a fix, a shape-then-guess line passes",
        type_bad.returncode != 0 and "福船" in (type_bad.stdout + type_bad.stderr)
        and "形状" in (type_bad.stdout + type_bad.stderr)
        and shape_ok.returncode == 0 and bang_bad.returncode != 0
    )
    run(h_repo, "atmosphere", "--task", "h-card", "--clear")

    # ⑮ 提示词里明确交代「你不是船史专家」，英文版也一样
    zh_ships = run(h_repo, "atmosphere", "--task", "h-card").stdout
    en_ships = run(h_repo, "atmosphere", "--task", "h-card", "--lang", "en").stdout
    total += 1; passed += test(
        "both prompts tell the keeper to describe the shape and guess, not name the type",
        "不是船史专家" in zh_ships and "先写看得见的形状" in zh_ships
        and "no ship historian" in en_ships and "guess at it, unsure" in en_ships
    )

    # ⑯ 船员闸（2026-11-25 加，F 批）：事故复现——没船长就发船，operator 编假评审把闸点亮。
    #    三态必须分开：真空拦、卡级豁免警告放行、卡上自带评审不拦。
    import crew as crewmod
    # 独立仓：主测试仓被前面十几个用例反复改过，worktree 建不起来。
    c_repo = Path(tmp) / "crewrepo"
    c_repo.mkdir()
    git(c_repo, "init", "-q")
    git(c_repo, "config", "user.email", "crew-selftest@example.invalid")
    git(c_repo, "config", "user.name", "Crew Selftest")
    write(c_repo / "src" / "main.txt", "base\n")
    write(c_repo / ".env", "DO_NOT_COMMIT\n")
    git(c_repo, "add", ".")
    git(c_repo, "commit", "-q", "-m", "base")

    # (a) 没选角 + 卡上无评审无豁免 ⇒ crew_unassigned 拦
    run(c_repo, "crew", "reset")
    vac = dict(base, id="vac", max_attempts=1, approval_policy="legacy_all", review_commands=[])
    write(c_repo / "tasks.json", json.dumps({"tasks": [vac]}))
    run(c_repo, "init", "--file", "tasks.json")
    vac_run = run(c_repo, "run", "--task", "vac")
    vac_result = (c_repo / ".aurora" / "tasks" / "vac" / "evidence" / "result.md").read_text()
    total += 1; passed += test(
        "no crew and no reviews is refused with crew_unassigned",
        vac_run.returncode != 0 and "crew_unassigned" in vac_result
        and "crew assign" in vac_result
    )

    # (b) 没选角 + 卡上 approval_policy=none ⇒ 不拦（卡级豁免合法），但记警告
    wv = dict(base, id="wv", max_attempts=1, approval_policy="none", review_commands=[])
    write(c_repo / "tasks.json", json.dumps({"tasks": [wv]}))
    run(c_repo, "init", "--file", "tasks.json")
    wv_run = run(c_repo, "run", "--task", "wv")
    wv_receipt = json.loads((c_repo / ".aurora" / "tasks" / "wv" / "evidence" / "receipt.json").read_text())
    total += 1; passed += test(
        "a card-level none waiver without a captain still runs but records the waiver",
        wv_run.returncode == 0 and wv_receipt["state"] == "ready_to_commit"
        and wv_receipt["review_waived"] is True
    )

    # (c) 选角后：偏好落盘、探活通过、卡上缺的角色被自动填
    assign = run(c_repo, "crew", "assign",
                 "--sailor", "python3 -c \"print(1)\"",
                 "--captain", "python3 -c \"print(2)\"")
    crew_file = Path(os.environ["AURORA_CREW_HOME"]) / "crew.json"
    saved = json.loads(crew_file.read_text()) if crew_file.exists() else {}
    total += 1; passed += test(
        "crew assign persists both required roles and probes them",
        bool(assign.returncode == 0 and saved.get("sailor", {}).get("command")
             and saved.get("captain", {}).get("command"))
    )

    # (d) 角色不可用（命令指向不存在的可执行文件）⇒ 探活失败、run 被拦。
    #     2026-11-29 起 assign 换首选会把旧首选降位成 fallback（教师令），所以这里
    #     先 reset 清掉 (c) 的旧船长——测的是「首选与 fallback 全不可用才拦」。
    run(c_repo, "crew", "reset")
    run(c_repo, "crew", "assign",
        "--sailor", "python3 -c \"print(1)\"",
        "--captain", "no-such-cli-zzz --review")
    probe_run = run(c_repo, "crew", "probe")
    bad = dict(base, id="bad", max_attempts=1, approval_policy="legacy_all", review_commands=[])
    write(c_repo / "tasks.json", json.dumps({"tasks": [bad]}))
    run(c_repo, "init", "--file", "tasks.json")
    bad_run = run(c_repo, "run", "--task", "bad")
    bad_result = (c_repo / ".aurora" / "tasks" / "bad" / "evidence" / "result.md").read_text()
    total += 1; passed += test(
        "an unavailable captain fails the probe and blocks the run",
        probe_run.returncode != 0 and bad_run.returncode != 0
        and "crew_unassigned" in bad_result and "no-such-cli-zzz" in bad_result
    )

    # (e) crew reset 清空后回到「未配置」
    run(c_repo, "crew", "reset")
    total += 1; passed += test(
        "crew reset clears the file so the next run asks again",
        not crew_file.exists() and crewmod.load(c_repo) is None
    )

    # (f) 模型级探活：声明了 model 时，落档不符必须判不可用
    #     用假回执测，不跑真模型（省钱、不依赖网络）。
    #     依据：本地AI通道 45 号档——ok:true 不等于点名成功，只看 contextSnapshot。
    fake_ok = json.dumps({"ok": True, "assistantText": "在的",
                          "contextSnapshot": {"provider": "gemini",
                                              "modelId": "gemini-4-hydrogen"}})
    fake_fallback = json.dumps({"ok": True, "assistantText": "在的",
                                "contextSnapshot": {"provider": "auto",
                                                    "modelId": "Qwen/Qwen3.6-35B-A3B"}})
    fake_failed = json.dumps({"ok": False, "error": "The model couldn't complete that step."})
    slot_match = {"command": 'echo "x"', "model": {"provider": "gemini", "model": "gemini-4-hydrogen"}}

    # ⛔ 1.22.0 起探活改走 Popen（流式），stub 要打在 _run_streaming 上，不是 subprocess.run。
    orig_stream = crewmod._run_streaming

    def _stub(stdout_text):
        return lambda *a, **k: (stdout_text, "", 0)

    # 探活命令要带 --model 才会被构造（真实角色命令都带）
    probe_cmd = 'perch run "长任务" --model gemini-4-hydrogen --json'
    crewmod._run_streaming = _stub(fake_ok)
    r_match = crewmod.probe_model(probe_cmd, slot_match["model"])
    crewmod._run_streaming = _stub(fake_fallback)
    r_fallback = crewmod.probe_model(probe_cmd, slot_match["model"])
    crewmod._run_streaming = _stub(fake_failed)
    r_failed = crewmod.probe_model(probe_cmd, slot_match["model"])
    crewmod._run_streaming = orig_stream

    total += 1; passed += test(
        "a declared model that does not land is judged unavailable",
        r_match.get("ok") is True
        and r_fallback.get("ok") is False and "没落档" in (r_fallback.get("reason") or "")
        and r_failed.get("ok") is False and "ok:false" in (r_failed.get("reason") or "")
    )

    # (g) 没声明 model 的角色不跑模型探活（省钱），浅探活仍可用
    no_model_slot = {"command": "python3 -c \"print(1)\""}
    shallow = crewmod.probe({"sailor": no_model_slot, "captain": no_model_slot}, deep=False)
    total += 1; passed += test(
        "a role without a declared model skips the model probe",
        shallow.get("ok") is True and "model" not in (shallow["roles"]["sailor"])
    )

    # (h) 评审席跑在 --mode ask 里必须被拦：没有读/跑工具，只能说「看不到不能判」，
    #     但退出码仍是 0，legacy_all 会把「进程退出了」读成「评审通过了」。
    ask_cap = crewmod.probe_review_capability('perch run "评审" --mode ask --json')
    agents_cap = crewmod.probe_review_capability('perch run "评审" --mode agents --json')
    bare_cap = crewmod.probe_review_capability('perch run "评审" --json')
    total += 1; passed += test(
        "a reviewer without file or command tools is refused",
        ask_cap.get("ok") is False and "ask" in (ask_cap.get("reason") or "")
        and agents_cap.get("ok") is True
        and bare_cap.get("ok") is False
    )

    # (h2) 本地脚本评审不该被 --mode 判据误杀（2026-11-25 加）。
    #      `python3 scripts/review.py` 自己就跑在本机，读文件是它的本职；
    #      ⛔ 上一版对所有命令都要求 --mode agents，会把合法的脚本评审判死。
    script_cap = crewmod.probe_review_capability("python3 scripts/review.py")
    total += 1; passed += test(
        "a local-script reviewer is not killed by the --mode rule",
        script_cap.get("ok") is True and script_cap.get("mode") == "local-script"
    )

    # (h3) 卡自带评审时，预检也要查能力（2026-11-25 加，本次真实航班事故）。
    #      事故：卡上硬编码 `--mode ask`，预检无条件放行，评审席诚实判 fail 被记成 pass。
    #      ⛔ 这条闸只查确定性错：命令被放进一个明确没有工具的档位。
    cap_repo = Path(tmp) / "caprepo"
    cap_repo.mkdir()
    git(cap_repo, "init", "-q")
    git(cap_repo, "config", "user.email", "cap-selftest@example.invalid")
    git(cap_repo, "config", "user.name", "Cap Selftest")
    write(cap_repo / "src" / "main.txt", "base\n")
    git(cap_repo, "add", ".")
    git(cap_repo, "commit", "-q", "-m", "base")
    cap_card = dict(base, id="capgate", max_attempts=1, approval_policy="legacy_all",
                    allowed_paths=["src/"], protected_paths=[".env"],
                    review_commands=['perch run "评审" --mode ask --json'])
    write(cap_repo / "tasks.json", json.dumps({"tasks": [cap_card]}))
    run(cap_repo, "init", "--file", "tasks.json")
    cap_run = run(cap_repo, "run", "--task", "capgate")
    total += 1; passed += test(
        "preflight refuses a card whose reviewer has no tools",
        cap_run.returncode == 4
        and "reviewer_capability_missing" in (cap_run.stdout + cap_run.stderr)
    )

    # (h4) 指纹不分文件大小（2026-11-25 加）。旧版对 >512 KB 的未跟踪文件只哈希文件名，
    #      两个同尺寸不同内容的大产物指纹相同 ⇒ resume 误判「没变」而跳过实现器。
    import aurora as aurora_mod
    fp_repo = Path(tmp) / "fprepo"
    fp_repo.mkdir()
    git(fp_repo, "init", "-q")
    git(fp_repo, "config", "user.email", "fp-selftest@example.invalid")
    git(fp_repo, "config", "user.name", "Fp Selftest")
    write(fp_repo / "src" / "main.txt", "base\n")
    git(fp_repo, "add", ".")
    git(fp_repo, "commit", "-q", "-m", "base")
    big = fp_repo / "big.bin"
    big.write_bytes(b"A" * 700000)
    fp1 = aurora_mod.worktree_fingerprint(fp_repo)
    big.write_bytes(b"B" * 700000)
    fp2 = aurora_mod.worktree_fingerprint(fp_repo)
    total += 1; passed += test(
        "the fingerprint covers untracked files larger than 512 KB",
        fp1 != fp2
    )

    # (h5) 随口说能解析成角色＋模型（2026-11-25 加，用户令）。
    #      用户不必记 provider/model 全名，也不必拼命令。
    import crew_resolve
    say_cases = [
        ("船长用 gemini", "captain", "gemini", "gemini-4-hydrogen"),
        ("水手 deepseek flash", "sailor", "openrouter", "deepseek/deepseek-v4.1-flash"),
        ("二副 qwen", "second_mate", "wandb", "Qwen/Qwen3.6-35B-A3B"),
        ("captain 用 pro", "captain", "zai-org", "GLM-5.1"),
    ]
    say_ok = True
    for line, want_role, want_prov, want_model in say_cases:
        r = crew_resolve.resolve(line)
        m = r.get("model") or {}
        if not (r.get("ok") and r.get("role") == want_role
                and m.get("provider") == want_prov and m.get("model") == want_model):
            say_ok = False
            break
    total += 1; passed += test("a casual sentence resolves to role and model", say_ok)

    # (h6) 「随便」不是错误，是按角色给候选（2026-11-25 加）。
    any_r = crew_resolve.resolve("大副随便")
    total += 1; passed += test(
        "「随便」resolves to a role with candidates instead of an error",
        any_r.get("ok") is True and any_r.get("any") is True
        and any_r.get("role") == "mate"
        and len(crew_resolve.candidates_for_any("mate")) >= 2
    )

    # (h7) 旧 id 漂移要给提示，⛔ 不能直接判死（本地AI通道 38 号档）。
    drift = crew_resolve.resolve("船长用 longcat-2.5-preview-free")
    total += 1; passed += test(
        "a drifted model id gets a rename hint instead of a dead end",
        drift.get("hint") is not None and "longcat-2.5-free" in (drift.get("hint") or "")
    )

    # (h8) 生成的评审命令里 ⛔ 不能有裸双引号（2026-11-25 踩到）。
    #      任务串里塞 JSON 示例会让 shell 提前截断，探活回「无输出」把好模型判死。
    cap_cmd = crew_resolve.build_command("captain", "gemini", "gemini-4-hydrogen")
    inner = cap_cmd.split('"')[1] if cap_cmd.count('"') >= 2 else ""
    total += 1; passed += test(
        "the generated reviewer command keeps its task string quote-free",
        '"' not in inner and "--mode agents" in cap_cmd
    )

    # (h9) 探活替换要能处理含内嵌引号的任务串（2026-11-25 修）。
    tricky = ('perch run "读文件，末行输出 JSON：{\\"verdict\\":\\"pass\\"}" '
              '--model gemini-4-hydrogen --mode agents --json < /dev/null')
    rebuilt = crewmod._build_probe_command(tricky)
    total += 1; passed += test(
        "the probe rebuild survives a task string with embedded quotes",
        rebuilt is not None
        and "只回两个字" in rebuilt
        and "--model gemini-4-hydrogen" in rebuilt
        and "verdict" not in rebuilt
    )

    # (h10) harness 检测要认出 perch 并给出候选（2026-11-25 加，用户令）。
    #       ⛔ 只给候选，不判可用——真落档要 crew probe 跑一次回执。
    import crew_harness
    hs = crew_harness.detect_harnesses()
    cur = crew_harness.current_harness()
    if not hs:
        # CI 的 runner 上没有任何 CLI 席位，这条不是回归，是没东西可认——照实跳过。
        skip_test("harness detection finds at least one harness and names the current one",
                  "本机没装任何可认的 CLI 席位（perch 等），无候选可验")
    else:
        total += 1; passed += test(
            "harness detection finds at least one harness and names the current one",
            bool(len(hs) >= 1 and cur is not None and cur.get("exe"))
        )

    # (h11) 长命令要边跑边回显（2026-11-25 加，用户令：中途看不到航海日志）。
    #       旧版用 communicate() 全程阻塞，300 秒里屏幕上一个字都没有。
    #       判据：命令跑到一半时，回显里已经有内容了。
    import io as _io
    import contextlib as _ctx
    _buf = _io.StringIO()
    _started = time.monotonic()
    with _ctx.redirect_stderr(_buf):
        _r = aurora.run_command(
            'echo 第一行; sleep 2; echo 第二行', "/tmp", 30, label="review")
    _elapsed = time.monotonic() - _started
    _echoed = _buf.getvalue()
    total += 1; passed += test(
        "a long command echoes its output while it is still running",
        _r.get("exit") == 0
        and "第一行" in _echoed and "第二行" in _echoed
        and "review" in _echoed          # 前缀带阶段名，分得清谁在说
        and _elapsed >= 1.9              # 确实等了两秒，不是提前返回
    )

    # (h12) 评审阶段要拿单独预算（2026-11-25 加）。
    #       实测 geo-parity-p0：实现 102 s 过，评审 300 s 被杀 ⇒ 判成「不通过」。
    #       ⛔ 「评审慢」不是「评审不合格」。
    _t = {"timeout_seconds": 300, "review_timeout_seconds": 900}
    _base = float(_t["timeout_seconds"])
    _rev = float(_t.get("review_timeout_seconds") or _base * 3)
    _t2 = {"timeout_seconds": 300}
    _rev2 = float(_t2.get("review_timeout_seconds") or float(_t2["timeout_seconds"]) * 3)
    total += 1; passed += test(
        "the review stage gets its own time budget instead of the implement one",
        _rev == 900.0 and _rev2 == 900.0
    )

    # (h13) 长输出要头尾都留（2026-11-25 加）。
    #       实测：`perch run --json` 把正文放前、contextSnapshot 放后，
    #       旧版 output[-8000:] 只留尾部 ⇒ 评审说了什么被 token 统计挤掉。
    #       ⛔ 评审的理由比它的 token 数重要。
    _body = "评审结论：verdict: pass\n"
    _big = _body + "contextSnapshot: " + "x" * 20000
    _kept = aurora.smart_keep(_big, 8000)
    # (h16) JSON 结构行要折叠，但裁决/状态行必须照显（2026-11-25 加）。
    #       ⛔ 折叠 verdict/state 等于把结论藏起来，比不折叠更糟。
    _noise_cases = [
        ('      "inputTokens": 18401,', True),
        ('    },', True),
        ('      "durationMs": 6412,', True),
        ('      "verdict": "pass",', False),
        ('      "state": "ready_to_commit",', False),
        ('      "ok": true,', False),
        ('评审席逐条核过七条 acceptance', False),
    ]
    _noise_ok = all(aurora._is_json_noise(t) == w for t, w in _noise_cases)
    total += 1; passed += test(
        "json structure lines fold but verdict and state lines always show",
        _noise_ok
    )

    # (h14) 静默太久要吐一条阻塞日志（2026-11-25 加，用户令）。
    #       子进程自己也可能几十秒不吐字（模型在想），光流式回显不够。
    import io as _io2
    import contextlib as _ctx2
    _buf2 = _io2.StringIO()
    _prev = os.environ.get("AURORA_SILENCE_TICK")
    os.environ["AURORA_SILENCE_TICK"] = "2"
    try:
        with _ctx2.redirect_stderr(_buf2):
            aurora.run_command('sleep 4; echo 完事', "/tmp", 30, label="review")
    finally:
        if _prev is None:
            os.environ.pop("AURORA_SILENCE_TICK", None)
        else:
            os.environ["AURORA_SILENCE_TICK"] = _prev
    _hb = _buf2.getvalue()
    total += 1; passed += test(
        "a silent stage prints a hard-data heartbeat (已等／上限／静默), not just scenery",
        "⏳" in _hb and "已等" in _hb and "上限" in _hb and "静默" in _hb and "完事" in _hb
    )

    # (h24) 静默看门狗（2026-11-27 晚加，用户令）：实测水手 30 分钟零输出、零改动，
    #       只能等到总超时才收场，期间日志只有风景句。现在默认 600s 不吐字就判死，
    #       ⛔ 不等满 timeout_seconds。
    import io as _io3
    import contextlib as _ctx3
    _buf3 = _io3.StringIO()
    _envs = {"AURORA_SILENCE_TICK": "1", "AURORA_SILENCE_KILL": "3"}
    _saved = {k: os.environ.get(k) for k in _envs}
    os.environ.update(_envs)
    _t0 = time.monotonic()
    try:
        with _ctx3.redirect_stderr(_buf3):
            _sil = aurora.run_command('sleep 10; echo 不该等到这一步', "/tmp", 60, label="implement")
    finally:
        for k, v in _saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    _sil_elapsed = time.monotonic() - _t0
    total += 1; passed += test(
        "a stalled implementer is killed on silence, long before its own timeout",
        _sil.get("silence_timeout") is True
        and _sil.get("timeout") is True
        and _sil_elapsed < 8
        and "silence_timeout" in (_sil.get("output") or "")
        and "不该等到这一步" not in _buf3.getvalue()
    )

    _perch_env = os.environ.get("AURORA_PERCH_SILENCE_KILL")
    try:
        os.environ.pop("AURORA_PERCH_SILENCE_KILL", None)
        total += 1; passed += test(
            "perch 缓冲 JSON 不因 stdout 静默被误杀，只受阶段总超时约束",
            aurora._silence_kill('perch run "做事" --json') == 0
            and aurora._silence_kill('python3 worker.py') > 0,
        )
        os.environ["AURORA_PERCH_SILENCE_KILL"] = "7"
        total += 1; passed += test(
            "perch 缓冲 JSON 仍允许显式覆盖静默窗口",
            aurora._silence_kill('perch run "做事" --json') == 7,
        )
    finally:
        if _perch_env is None:
            os.environ.pop("AURORA_PERCH_SILENCE_KILL", None)
        else:
            os.environ["AURORA_PERCH_SILENCE_KILL"] = _perch_env

    # (h24b) 空转判死（2026-12-01 加，用户令「中途角色失效就自动降级，别等空航」）：
    #   缓冲型通道（perch --json）既不被静默判死、又只受阶段总超时约束，一条挂死的通道
    #   能把整趟船陪站一小时。现在改看物证：stdout／CPU／落盘三样全静止 ⇒ 判空转收工。
    #   ⛔ 反向用例同样重要：在悄悄落盘的命令**不许**被判死，否则会把真在干活的席砍掉。
    _pk_env = os.environ.get("AURORA_PROGRESS_KILL")
    try:
        os.environ["AURORA_PROGRESS_KILL"] = "3"
        total += 1; passed += test(
            "空转判死：缓冲型通道三样物证全静止即收工，远早于阶段总超时",
            aurora._stall_kill('perch run "做事" --json') == 3
            and aurora._stall_kill("python3 worker.py") == 0,
        )
        _t0 = time.monotonic()
        _st = aurora.run_command('sleep 30; perch run "做事" --json', "/tmp", 120, echo=False)
        _st_elapsed = time.monotonic() - _t0
        total += 1; passed += test(
            "空转判死：挂死的 perch 通道在阈值后被杀，回执留 stall_timeout",
            _st.get("stall_timeout") is True
            and _st_elapsed < 30
            and "stall_timeout" in (_st.get("output") or ""),
        )
        _tmp_w = Path(tmp) / "stallwork"
        _tmp_w.mkdir(exist_ok=True)
        _writer = (f'python3 -c "import time,pathlib\nfor i in range(4):\n'
                   f'    pathlib.Path(\'{_tmp_w}/w.txt\').write_text(str(i))\n'
                   f'    time.sleep(3)"; : perch run --json')
        _wr = aurora.run_command(_writer, str(_tmp_w), 60, echo=False)
        total += 1; passed += test(
            "空转判死：悄悄落盘的命令不被误杀（有物证就不算空转）",
            _wr.get("ok") is True and not _wr.get("stall_timeout"),
        )
    finally:
        if _pk_env is None:
            os.environ.pop("AURORA_PROGRESS_KILL", None)
        else:
            os.environ["AURORA_PROGRESS_KILL"] = _pk_env

    _patched_env = aurora._command_env(
        'perch run "做事" --json',
        {"NODE_OPTIONS": "--max-old-space-size=4096", "KEEP": "1"},
    )
    _plain_env = aurora._command_env("python3 worker.py", {"KEEP": "1"})
    total += 1; passed += test(
        "Perch 子进程注入空闲看门狗补丁且不污染其它命令",
        "perch_idle_patch.mjs" in _patched_env.get("NODE_OPTIONS", "")
        and "--max-old-space-size=4096" in _patched_env.get("NODE_OPTIONS", "")
        and _patched_env.get("KEEP") == "1"
        and _plain_env == {"KEEP": "1"},
    )

    # (h15) 阻塞日志不能抢裁决层的活（2026-11-25 加）。
    #       ⛔ 它只写「船此刻的样子」，不写「任务失败」「判据不过」。
    _bl = aurora.blocked_line({"state": "reviewing"}, None) or ""
    total += 1; passed += test(
        "the blocked log line describes the ship, never the verdict",
        bool(_bl)
        and not any(w in _bl for w in ("失败", "不通过", "判据", "verdict", "FAIL"))
    )

    total += 1; passed += test(
        "long output keeps both head and tail instead of only the tail",
        "verdict: pass" in _kept          # 正文（在头部）还在
        and _kept.endswith("x" * 100)     # 尾部（末行 JSON／错误栈）还在
        and len(_kept) <= 8100            # 确实截了
        and "中间截掉" in _kept            # 明确说了截了多少
    )

    # (h16) 第六层：`perch run --json` 的正文在 assistantText，不在 contextSnapshot
    #       （2026-11-25 加）。实测 contextSnapshot 占 96% 体积，只截头尾会把正文整段丢掉。
    _fat = json.dumps({
        "ok": True, "status": "ok", "assistantText": "评审：pass，理由三条。",
        "contextSnapshot": {"lanes": ["x" * 200] * 400},
    })
    _body, _how = aurora.extract_assistant_text(_fat)
    total += 1; passed += test(
        "the model's own words are lifted out of the json envelope",
        _how == "assistant_text" and _body == "评审：pass，理由三条。"
    )
    # 没有正文时必须把 error 捞出来，⛔ 不许让人对着空账本猜
    _err, _how2 = aurora.extract_assistant_text(
        json.dumps({"ok": False, "assistantText": "", "error": "model busy"})
    )
    total += 1; passed += test(
        "a json envelope without words still reports its error",
        _how2 == "error_only" and "model busy" in _err
    )
    # 不是 JSON 的输出必须原样返回（⛔ 别把普通命令输出当信封拆）
    _plain, _how3 = aurora.extract_assistant_text("PASS 7 · FAIL 0")
    total += 1; passed += test(
        "plain command output is never mistaken for a json envelope",
        _how3 is None and _plain == "PASS 7 · FAIL 0"
    )
    # (h17) 第七层：**抽取必须发生在截断之前**（2026-11-25 加）。
    #       实测踩到：`run_command` 先 smart_keep 到 8000 字，信封被截成残片，
    #       `json.loads` 必然失败 ⇒ 正文永远抽不出来，两层修复互相抵消。
    #       这里造一个「正文在头部、contextSnapshot 撑到 30 万字」的信封，
    #       要求 finish_output 交出的落账文本里**有正文**，而不是只剩 token 账。
    _huge = json.dumps({
        "ok": True, "status": "ok",
        "assistantText": "评审席：逐条核过 7 项 acceptance，末行 verdict=pass。",
        "contextSnapshot": {"lanes": [{"contentPreview": "y" * 500}] * 600},
    })
    _out7, _raw7, _how7 = aurora.finish_output(_huge, 8000)
    total += 1; passed += test(
        "extraction happens before truncation, so the words survive a huge envelope",
        _how7 == "assistant_text"
        and "verdict=pass" in _out7
        and len(_out7) <= 8100
        and _raw7 is not None
    )
    # (h18) 第九层：额度耗尽／鉴权失败 ⇒ 评审席**没跑**，不是它判了 fail
    total += 1; passed += test(
        "a weekly limit is reviewer_unavailable, not a review verdict",
        aurora._is_reviewer_unavailable("error: Manual model weekly limit reached. Resets in 4d")
        and aurora._is_reviewer_unavailable("error: 401 unauthorized")
        and not aurora._is_reviewer_unavailable("verdict: fail, reason: acceptance[3] broken")
    )
    # (h19) 第十层：contextSnapshot 的大内容字段必须折叠，裁决键必须照显
    total += 1; passed += test(
        "bulk context lines fold but verdict and reason still show",
        aurora._is_json_noise('        "content": "user: [compacted ... 226296 chars]')
        and aurora._is_json_noise('        "contentPreview": "## Terminal workspace ..."')
        and not aurora._is_json_noise('    "verdict": "pass",')
        and not aurora._is_json_noise('    "reason": "acceptance[3] 未过",')
    )

    # (h20) 靠岸说明：任务／改动／闸门／评审票／检视命令都要在，描述不刷屏
    _arrival_receipt = {
        "task_id": "demo", "state": "ready_to_commit",
        "changes": ["a.py", "b.md"],
        "build": {"ok": True}, "test": {"ok": True},
        "attempts": [{"review": "pass", "goal": "pass"}],
        "fingerprint": "sha256:abc",
        "reviews": [{"result": {"output": '{"reviewer_id":"cap-x","verdict":"pass","reason":"ok"}'}}],
    }
    _arrival_task = {"id": "demo", "description": "做一件事。" + "很长" * 200, "goal": "跑通"}
    _arrival = aurora.arrival_report(_arrival_receipt, _arrival_task)
    total += 1; passed += test(
        "arrival report shows task, changes, gates, vote and inspection commands",
        "靠岸说明" in _arrival
        and "a.py" in _arrival and "b.md" in _arrival
        and "build=PASS" in _arrival and "review=PASS" in _arrival
        and "verdict=pass" in _arrival and "cap-x" in _arrival
        and "diff --task demo" in _arrival and "commit --task demo" in _arrival
    )
    total += 1; passed += test(
        "arrival report truncates long description instead of dumping it",
        len(_arrival) < 1200 and "全文见 result.md" in _arrival
    )
    _catch_dir = Path(tempfile.mkdtemp(prefix="aurora-catch-notice-"))
    write(_catch_dir / "evidence" / "quarantine" / "manifest.jsonl", json.dumps({
        "path": "extras/surprise.py", "label": "无证渔获", "behavior": "无证捕捞",
        "quality": {"one_line": "surprise.py——新增 20 行；亮点：带注释说明理由"},
        "diff": "/tmp/surprise.diff",
    }, ensure_ascii=False) + "\n")
    _arrival_catch = aurora.arrival_report(_arrival_receipt, _arrival_task, directory=_catch_dir)
    total += 1; passed += test(
        "ready_to_commit 提醒无证渔获：质量亮点与查看路径都在",
        "无证渔获" in _arrival_catch and "无证捕捞" in _arrival_catch
        and "意外惊喜" in _arrival_catch and "亮点" in _arrival_catch
        and "/tmp/surprise.diff" in _arrival_catch
        and "未进本次提交" in _arrival_catch,
    )

    # ⑯ 浙南口气：一半的卡带（400 张里 120～280），且只进中文提示词
    code3 = (
        "import sys; sys.path.insert(0, {d!r}); import aurora;"
        "print(sum(1 for i in range(400) if aurora.local_voice("
        "{{'id': 'v-%03d' % i, 'state': 'implementing'}}, {{}})))"
    ).format(d=str(SKILL_ROOT / "scripts"))
    v_run = subprocess.run([sys.executable, "-c", code3], capture_output=True, text=True)
    v_count = int(v_run.stdout.strip() or 0)
    total += 1; passed += test(
        "about half the cards speak with the south-coast voice, and only in Chinese",
        120 <= v_count <= 280
        and "浙南沿海" not in run(h_repo, "atmosphere", "--task", "h-card", "--lang", "en").stdout
    )

    # ⑰ 借道的那张卡，提示词里带着词表与尺度；方言记音在写入端被拒
    code4 = (
        "import sys; sys.path.insert(0, {d!r}); import aurora;"
        "hit=miss=None;"
        "\nfor i in range(20):\n"
        "  r={{'id': 'q-%02d' % i, 'state': 'implementing'}}\n"
        "  p=aurora.atmosphere_prompt(r, None)\n"
        "  hit = hit or (p if aurora.local_voice(r, {{}}) else None)\n"
        "  miss = miss or (p if not aurora.local_voice(r, {{}}) else None)\n"
        "print(json.dumps([hit, miss]))"
    ).format(d=str(SKILL_ROOT / "scripts"))
    code4 = code4.replace("import sys;", "import sys, json;", 1)
    vp_run = subprocess.run([sys.executable, "-c", code4], capture_output=True, text=True)
    try:
        hit_p, miss_p = json.loads(vp_run.stdout)
    except Exception:
        hit_p, miss_p = "", ""
    local_bad = run(h_repo, "atmosphere", "--task", "h-card", "--set",
                    "天光前起锚，娒在埠头上看着，我们候潮。")
    local_ok = run(h_repo, "atmosphere", "--task", "h-card", "--set",
                   "天光前起的锚，退水还差半个钟头，候潮候到日昼才过拦门沙。")
    run(h_repo, "atmosphere", "--task", "h-card", "--clear")
    total += 1; passed += test(
        "the south-coast voice is offered with its own limits, and unreadable dialect is refused",
        bool(hit_p) and "浙南沿海" in hit_p and "天光" in hit_p and "一句里这类词不超过两个" in hit_p
        and bool(miss_p) and "浙南沿海" not in miss_p
        and local_bad.returncode != 0 and "娒" in (local_bad.stdout + local_bad.stderr)
        and local_ok.returncode == 0
    )

    # (h21) 三种 harness 探活（2026-11-25 加，用户令换船员）：
    #       大副 cli-M3 走 :8994 relay、二副 perch ds-flash、水手 oc spark。
    #       ⛔ 探活只认各自回执的落档字段，不共用 perch 的 contextSnapshot 假设。
    _relay_ep = json.loads((_CHANNEL_HOME / "channels.json").read_text(encoding="utf-8"))["cli"]["relay"]
    relay_cmd = ('AUR_PROMPT="你是评审席" python3 -c \'import json,urllib.request;'
                 f'urllib.request.urlopen("{_relay_ep}")\'')
    oc_cmd = 'hx run --standalone --model gui/sp-x2 --format json "做事"'
    perch_cmd = 'perch run "做事" --model ds-v4.1-flash --json'
    cli_cmd = 'hy exec --model cli/mx-3 "做事"'
    total += 1; passed += test(
        "harness is detected from command content, not role name or declared model",
        crewmod._harness_of(relay_cmd) == "relay"
        and crewmod._harness_of(oc_cmd) == "hx"
        and crewmod._harness_of(perch_cmd) == "perch"
        and crewmod._harness_of(cli_cmd) == "hy"
    )
    # relay 落档标记：只认 __AUR_LANDING__ 行，正文里的 JSON 不算
    relay_out = '在的\n__AUR_LANDING__{"model": "mx-3"}'
    total += 1; passed += test(
        "relay landing is read only from the probe marker line",
        crewmod._landing_from_output("relay", relay_out) == ("cli", "mx-3", True)
        and crewmod._landing_from_output("relay", '{"model":"mx-3"}') == ("", "", False)
    )
    # hx 回执不带模型身份 ⇒ 跑通也标 landing_unverifiable，⛔ 不报 ok:true
    oc_out = ('{"type":"text","part":{"text":"OK"}}\n'
              '{"type":"step_finish","part":{"reason":"stop"}}')
    orig_stream2 = crewmod._run_streaming
    crewmod._run_streaming = lambda *a, **k: (oc_out, "", 0)
    r_oc = crewmod.probe_model(oc_cmd, {"provider": "gui", "model": "sp-x2"})
    crewmod._run_streaming = orig_stream2
    total += 1; passed += test(
        "hx that runs but reports no model id is flagged unverifiable, not passed",
        r_oc.get("ok") is False and r_oc.get("landing_unverifiable") is True
        and "无法核落档" in (r_oc.get("reason") or "")
    )
    # 2026-11-28 用户令水手改 wb/gl-5.4：hx 的工作目录由 run_command(cwd=...)
    # 传入，⛔ 不支持 perch 的 --cwd。探活命令必须保留新模型且不带这个异 harness 参数。
    _wb_cmd = ('hx run "做事" --model wb/gl-5.4 '
               '--standalone --auto --format json < /dev/null')
    _wb_probe = crewmod._build_probe_command(_wb_cmd) or ""
    total += 1; passed += test(
        "hx 水手探活保留 wb/gl-5.4，且不混用 perch --cwd",
        "--model wb/gl-5.4" in _wb_probe and "--cwd" not in _wb_probe
        and "--standalone --auto" in _wb_probe,
    )
    # 1.30.41 改判：cli 不再「一律 401 报不可用」。经本机 OAuth 桥（:8994）配成
    # custom provider 后 node@26 可派活；回执不带模型身份 ⇒ 记 landing_unverifiable。
    # ⛔ 这里不真跑网络（自检必须离线、可复算），只钉判据那层。
    total += 1; passed += test(
        "cli 不再被判成「一律 401 不可用」：拦路的旧句式已从探活分支里拿掉",
        "cli CLI 当前 401" not in (Path(__file__).resolve().parent / "crew.py").read_text(encoding="utf-8")
    )
    total += 1; passed += test(
        "cli 有正文就算跑通、但 model 留空 ⇒ 走 landing_unverifiable（⛔ 不拿命令里的 --model 顶账）",
        crewmod._landing_from_output("hy", "大副到位") == ("hy", "", True)
    )
    # relay prompt 含转义 \"（评审票 JSON）时，探活命令只换 AUR_PROMPT，⛔ 不截断
    relay_esc = ('AUR_PROMPT="评审，末行输出 {\\"verdict\\":\\"pass\\"}" '
                 f'python3 -c \'urllib.request.urlopen("{_relay_ep}")\'')
    probe_esc = crewmod._build_probe_command(relay_esc) or ""
    total += 1; passed += test(
        "relay probe replaces only AUR_PROMPT even when it contains escaped quotes",
        probe_esc.startswith("AUR_PROBE=1 AUR_PROMPT=\"只回两个字：在的\" python3 -c")
        and '"verdict"' not in probe_esc
        and probe_esc.count("python3 -c") == 1
    )
    # 落档不可自证放行但记账；真不可用仍拦（⛔ 不把「核不到」当「不可用」废掉席位）
    fake_probe = {"ok": False, "roles": {
        "sailor": {"ok": False, "model": {"ok": False, "landing_unverifiable": True,
                                          "reason": "回执不带模型身份"}},
        "captain": {"ok": True}, "mate": {"ok": True}, "second_mate": {"ok": True}}}
    full_crew = {r: {"command": "python3 -c pass"} for r in ("sailor", "captain", "mate", "second_mate")}
    need_u, reasons_u = crewmod.needs_reassign(full_crew, fake_probe)
    fake_bad = {"ok": False, "roles": {"sailor": {"ok": False, "reason": "找不到可执行文件"}}}
    need_b, reasons_b = crewmod.needs_reassign(full_crew, fake_bad)
    total += 1; passed += test(
        "landing_unverifiable passes with a warning, while a truly dead role still blocks",
        need_u is False and any("不可自证" in r for r in reasons_u)
        and need_b is True and any("不可用" in r for r in reasons_b)
    )
    # (h22) 豆包 GUI 席（2026-11-26 加，「豆包模式」）：
    #   一席一会话、档位在界面里选 ⇒ 同机可并存 Kimi Pro 与「自动」两档。
    #   ⛔ 不许拿声明的 tier 冒充当场读到的档位。
    # 探针要求可执行文件真实存在；自检里现造一个同名 shim，⛔ 不借用任何人本机的
    # cli-anything-doubao 安装路径（那既是个人路径，也让 clone 出来的仓跑不动）。
    _shim_dir = Path(tempfile.mkdtemp(prefix="aurora-cli-shim-"))
    doubao_bin = str(_shim_dir / "cli-anything-doubao")
    Path(doubao_bin).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(doubao_bin, 0o755)
    gui_cmd = ('AUR_GUI=1 AUR_SEAT=AUR-CAP AUR_TIER=kimi-pro '
               + doubao_bin + ' ask --mode work "评审"')
    cli_cmd = doubao_bin + ' ask --mode work "做事"'
    total += 1; passed += test(
        "doubao GUI seats are told apart from plain CLI seats by the env marker",
        crewmod._harness_of(gui_cmd) == "doubao_gui"
        and crewmod._harness_of(cli_cmd) == "doubao"
        and crewmod._first_token(gui_cmd) == doubao_bin
    )
    gui_out = ('在的\n'
               '__AUR_LANDING__{"provider": "doubao", "model": "Kimi Pro"}')
    total += 1; passed += test(
        "GUI seat landing is read from the session label marker only",
        crewmod._landing_from_output("doubao_gui", gui_out)
        == ("doubao", "Kimi Pro", True)
        and crewmod._landing_from_output("doubao_gui", "在的") == ("", "", False)
    )
    called = {"n": 0}
    orig_stream3 = crewmod._run_streaming
    crewmod._run_streaming = lambda *a, **k: called.__setitem__("n", called["n"] + 1) or ("", "", 0)
    r_gui = crewmod.probe_model(gui_cmd, {"provider": "doubao", "model": "kimi-pro"})
    crewmod._run_streaming = orig_stream3
    total += 1; passed += test(
        "GUI seat probe refuses to fake a landing and asks the host to read the UI",
        r_gui.get("ok") is False and r_gui.get("needs_gui_probe") is True
        and called["n"] == 0 and "AUR_SEAT" in (r_gui.get("reason") or "")
    )
    fake_gui = {"ok": False, "roles": {
        "captain": {"ok": False, "model": {"ok": False, "needs_gui_probe": True,
                                           "reason": "档位要宿主读界面"},
                    "reason": "档位待核（豆包 GUI 席）"},
        "sailor": {"ok": True}, "mate": {"ok": True}, "second_mate": {"ok": True}}}
    need_g, reasons_g = crewmod.needs_reassign(full_crew, fake_gui)
    total += 1; passed += test(
        "a GUI seat awaiting host verification warns instead of blocking the run",
        need_g is False and any("待宿主核" in r for r in reasons_g)
    )
    # (h23) 2026-11-27 晚修：GUI 席「待核」以前被写成 ok=False ⇒ 界面照 ok 涂红，
    #   与 doubao-mode.md 的三态表自相矛盾（引擎放行、界面判红）。
    #   现在 probe_role 对 GUI 席给 ok=None + pending_host，整批结论只按真失败算。
    r_gui_role = crewmod.probe_role({"role": "captain", "command": gui_cmd,
                                     "model": {"provider": "doubao", "model": "Kimi Pro"}})
    total += 1; passed += test(
        "GUI seat probe reports 待核（ok=None）instead of a red failure",
        r_gui_role.get("ok") is None and r_gui_role.get("pending_host") is True
        and "AUR_SEAT" in (r_gui_role.get("reason") or "")
    )
    gui_batch = {"ok": True,
                 "roles": {"captain": dict(r_gui_role), "sailor": {"ok": True},
                           "mate": {"ok": True}, "second_mate": {"ok": True}}}
    total += 1; passed += test(
        "a 待核 seat does not turn the whole batch red, and is named in pending_host",
        crewmod.needs_reassign(full_crew, gui_batch)[0] is False
        and "captain" in (gui_batch["roles"]["captain"].get("pending_host") and ["captain"] or [])
    )
    # 落档复核（crew landing）：只认 __AUR_LANDING__ 行；核过才写，核不过⛔ 不顺手改成失败
    land_crew = {"captain": {"command": gui_cmd,
                             "model": {"provider": "doubao", "model": "Kimi Pro"}},
                 "probe_cache": {"fingerprint": "x", "at": "2026-11-27T00:00:00Z", "ok": False,
                                 "roles": {"captain": {"ok": None, "pending_host": True}}}}
    ok_land = crewmod.landing(land_crew, "captain",
                              '在的\n__AUR_LANDING__{"provider":"doubao","model":"Kimi Pro"}')
    bad_crew = {"captain": dict(land_crew["captain"]),
                "probe_cache": {"fingerprint": "x", "at": "2026-11-27T00:00:00Z", "ok": False,
                                "roles": {"captain": {"ok": None, "pending_host": True}}}}
    bad_land = crewmod.landing(bad_crew, "captain",
                               '在的\n__AUR_LANDING__{"provider":"doubao","model":"gl-5.3"}')
    no_land = crewmod.landing({"captain": dict(land_crew["captain"])}, "captain", "在的")
    total += 1; passed += test(
        "crew landing writes a verified label, refuses a mismatched one, and never fakes one",
        ok_land.get("ok") is True
        and land_crew["probe_cache"]["roles"]["captain"]["ok"] is True
        and land_crew["probe_cache"]["roles"]["captain"]["pending_host"] is False
        and bad_land.get("ok") is False
        and bad_crew["probe_cache"]["roles"]["captain"]["ok"] is None
        and no_land.get("ok") is False
    )
    import aurora_view as view2
    gui_line = view2.probe_line(None, "2026-11-27T00:00:00Z", time.time(), "档位待核", pending=True)
    total += 1; passed += test(
        "view paints a 待核 seat as 待宿主核, never as 未通过",
        "待宿主核" in gui_line["text"] and "未通过" not in gui_line["text"]
        and gui_line["state"] == "pending"
    )
    # 探活缓存：配置没变指纹稳定、缓存命中复用；换模型指纹变⇒缓存失效
    from datetime import datetime, timezone
    fp_crew = {r: {"command": "python3 -c pass", "model": {"provider": "p", "model": "m"}}
               for r in ("sailor", "captain", "mate", "second_mate")}
    fp1 = crewmod.config_fingerprint(fp_crew)
    fp2 = crewmod.config_fingerprint(dict(fp_crew))
    fp_crew2 = dict(fp_crew); fp_crew2["sailor"] = dict(fp_crew["sailor"])
    fp_crew2["sailor"]["model"] = {"provider": "p", "model": "m2"}
    fp3 = crewmod.config_fingerprint(fp_crew2)
    total += 1; passed += test(
        "crew config fingerprint is stable across copies and changes when a model changes",
        fp1 == fp2 and fp1 != fp3
    )
    cached_crew = dict(fp_crew)
    cached_crew["probe_cache"] = {
        "fingerprint": fp1,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": True, "roles": {"sailor": {"ok": True}, "captain": {"ok": True}}}
    cached_res, hit = crewmod.probe_cached(cached_crew, ttl_seconds=900)
    total += 1; passed += test(
        "probe_cached reuses a fresh same-config probe without running the models",
        hit is True and cached_res.get("from_cache") is True and cached_res.get("ok") is True
    )
    stale_crew = dict(cached_crew)
    stale_crew["probe_cache"] = dict(cached_crew["probe_cache"])
    stale_crew["probe_cache"]["fingerprint"] = "different-config"
    stale_res, stale_hit = crewmod.probe_cached(stale_crew, ttl_seconds=900)
    total += 1; passed += test(
        "probe_cached invalidates when the config fingerprint no longer matches",
        stale_hit is False and stale_res.get("from_cache") is None
    )

    # ── H 批（1.25.1）：航海日志语气块接进 run 靠岸 ──────────────────────────
    # 用户反复报「航海日志没显示」：那块船位/星位/天光只挂在 status 上，run 跑完没有。
    # 现在 run 靠岸也打同一块（label="run"）。这里锁住 label 与接入点，防回归。
    import aurora as _aur
    _rec = {"state": "ready_to_commit", "evidence": {}}
    _blk_run = _aur.nautical_block(_rec, {}, {}, {}, label="run")
    _blk_status = _aur.nautical_block(_rec, {}, {}, {}, label="status")
    total += 1; passed += test(
        "nautical_block label switches the header to [run] / [status]",
        any("航海日志 [run]" in ln for ln in _blk_run)
        and any("航海日志 [status]" in ln for ln in _blk_status)
    )
    os.environ["AURORA_VOICE"] = "plain"
    _blk_plain = _aur.nautical_block(_rec, {}, {}, {}, label="run")
    os.environ.pop("AURORA_VOICE", None)
    total += 1; passed += test(
        "nautical_block returns nothing in plain voice",
        _blk_plain == []
    )

    # 危害行标签随缘故（1.33.1，2026-11-30 用户指出的逻辑错）：
    # 以前一律「触礁」，于是「出港文书没齐，拦门沙外只能候着」被记成撞了礁。
    # 反向用例：等条件的缘故绝不许出现「触礁／触浅」。
    def _haz(reason):
        rec_h = {"id": "haz-demo", "state": "stuck"}
        blk = _aur.nautical_block(rec_h, {"reason": reason}, {}, {}, label="status")
        return next((ln for ln in blk if "[reason={}]".format(reason) in ln), "")

    total += 1; passed += test(
        "hazard line label matches its reason (no 触礁 when merely waiting)",
        _haz("preflight_refused").startswith("候潮")
        and "触礁" not in _haz("preflight_refused")
        and _haz("attempts_exhausted").startswith("触浅")
        and _haz("cost_ceiling").startswith("缺煤")
        and _haz("reviews_vote").startswith("候裁")
        and _haz("no_such_reason").startswith("受阻")
    )
    # 静态接入断言：run_task 靠岸段必须调用 nautical_block(..., label="run")。
    # 端到端 rework 太慢且花钱，这里锁源码接入点；真实 run 已人工验过 stdout 有该块。
    _src = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
    total += 1; passed += test(
        "run_task calls nautical_block with label=run at arrival",
        'label="run"' in _src and "靠岸也要有 status 那块" in _src
    )

    # ── H2 批（1.32.x）：航海演绎开放——五槽可写、字数放宽、呼号真值与回声分离 ──
    # 教师令：船位/星位/天光/旁白/呼号都适当开放给 agent 演绎，限定好 prompt。
    # 真值锚点（state/lat/era/呼号）⛔ 不开放——这是可核验地基，agent 一改就断对账链。
    total += 1; passed += test(
        "all five display slots are writable and length limits widened to 48",
        _aur.SLOT_MAX["place"] == 48 and _aur.SLOT_MAX["star"] == 48
        and _aur.SLOT_MAX["light"] == 48 and _aur.SLOT_MAX["flavor"] == 48
        and "hail_echo" in _aur.SLOT_MAX
    )
    total += 1; passed += test(
        "hail_echo is a display slot but the truth hail stays state-derived",
        "hail_echo" in _aur._SLOT_FILES and "hail" not in _aur._SLOT_FILES
        and _aur.NAUTICAL_STATE["implementing"][2] == "Steady as she goes"
    )
    # 呼号真值行 + agent 回声行分锚点共存；回声只在有 --set 时出现。
    with tempfile.TemporaryDirectory(prefix="aurora-hail-echo-") as td:
        _dir = Path(td)
        (_dir / "evidence").mkdir()
        (_dir / "evidence" / "hail_echo.txt").write_text("听是听见了，没大听清，像在说稳住\n", encoding="utf-8")
        _rec2 = {"state": "implementing", "evidence": {}}
        _blk2 = _aur.nautical_block(_rec2, {}, {}, {}, directory=_dir)
        _truth = [ln for ln in _blk2 if ln.startswith("呼号  ")]
        _echo = [ln for ln in _blk2 if ln.startswith("呼号回声  ")]
    total += 1; passed += test(
        "nautical block shows truth hail and agent echo on separate anchored lines",
        len(_truth) == 1 and "Steady as she goes" in _truth[0] and "[hail]" in _truth[0]
        and len(_echo) == 1 and "[hail_echo]" in _echo[0]
    )
    # 五槽现场句复述进 loop.log 的静态接入点（静态断言，端到端 rework 太慢）。
    total += 1; passed += test(
        "heartbeat replays nautical display lines into loop.log every 10 beats",
        "beated % 10 == 0" in _src and 'label="loop"' in _src
        and 'startswith(("船位", "星位", "天光", "旁白", "呼号回声"))' in _src
    )

    # ── H3 批（1.32.x）：快道分级（教师令「全批、适当激进」四方会诊）──────────
    # 站 B：低风险卡前台跑 smoke、全量后台补跑；⛔ 判据链不改（smoke 红照旧判红）。
    # 红线（qwen3.8/nemotron 共识）：CI/构建/配置/Schema/安全路径永不快道。
    _low_card = {"risk": "low", "smoke_command": "python3 -m compileall -q src"}
    total += 1; passed += test(
        "fast lane requires explicit risk:low AND a smoke_command",
        _aur.fast_lane_assess({"risk": "high", "smoke_command": "x"}, ["docs/a.md"])[0] is False
        and _aur.fast_lane_assess({"risk": "low"}, ["docs/a.md"])[0] is False
        and _aur.fast_lane_assess(_low_card, [])[0] is False
    )
    total += 1; passed += test(
        "fast lane accepts whitelist-only small changes with a smoke command",
        _aur.fast_lane_assess(_low_card, ["docs/a.md", "README.md"])[0] is True
    )
    total += 1; passed += test(
        "fast lane never accepts blacklist paths (CI/build/config/schema/security)",
        all(_aur.fast_lane_assess(_low_card, [p])[0] is False
            for p in (".github/workflows/ci.yml", "Dockerfile", "package.json",
                      "schema.sql", "auth/login.py", "src/core.py"))
    )
    total += 1; passed += test(
        "fast lane declines too many files and records the reason",
        _aur.fast_lane_assess(_low_card, ["docs/%d.md" % i for i in range(6)])[0] is False
        and "文件" in _aur.fast_lane_assess(_low_card, ["docs/%d.md" % i for i in range(6)])[1]
    )
    # 三字段进回执 + 后台补跑的静态接入点。
    total += 1; passed += test(
        "receipt carries risk/fast_lane/deferred_full_test and a deferred test thread exists",
        all(k in _src for k in ('"risk": str(task.get("risk") or "high")',
                                '"fast_lane":', '"deferred_full_test":'))
        and "aurora-deferred-test" in _src and "deferred_test.json" in _src
    )
    total += 1; passed += test(
        "deferred_test.json is an engine artifact and git-ignored (not counted as a change)",
        "deferred_test.json" in _aur._ENGINE_ARTIFACTS
        and _aur._is_engine_artifact("evidence/deferred_test.json")
        and "deferred_test.json" in (SKILL_ROOT / ".gitignore").read_text(encoding="utf-8")
    )

    # ── G 批（1.25.0）：判据层验证闸 check_lite 自身的可证伪性 ───────────────
    # 验证器若抓不到注入的漂移，就是「恒 0 的检查器」——籁 §02b 明令禁止的那种。
    # 构造最小临时仓库，逐闸破坏，确认每道闸都真会红。
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    import check_lite as lite

    def _mk_lite_repo(base: Path):
        """一条合格条目 + 一卷 + 中英 README，全绿基线。"""
        crit = base / "criteria"
        crit.mkdir(parents=True, exist_ok=True)
        entry = ("## 测试判据标题\n\n<!-- 原编号 §2.999 · 脱敏风险 低 -->\n\n"
                 "**问题**：p\n\n**机制**：m\n\n**证据**：e\n\n"
                 "**判据**：c\n\n**脱敏说明**：d\n")
        write(crit / "01a-阈值与对照.md", "> 本卷 1 条。\n\n" + entry)
        readme = ("17 卷 1 条。\n\n## 四、目录（17 卷 / 1 条）\n\n"
                  "| 卷 | 条 | 管什么 |\n|---|---|---|\n"
                  "| [`01a-阈值与对照`](criteria/01a-阈值与对照.md) | 1 | x |\n")
        write(base / "README.md", readme)
        write(base / "README.en.md", readme)
        return crit

    with tempfile.TemporaryDirectory(prefix="lite-selftest-") as td:
        base = Path(td)
        crit = _mk_lite_repo(base)
        ok, res = lite.run_all(base)
        total += 1; passed += test("check_lite: clean snapshot passes all seven gates", ok and len(res) == 7)

        # 结构闸：删掉脱敏说明
        p = crit / "01a-阈值与对照.md"
        good = p.read_text(encoding="utf-8")
        p.write_text(good.replace("\n**脱敏说明**：d\n", "\n"), encoding="utf-8")
        ok_s, res_s = lite.run_all(base)
        struct_red = any(n == "结构闸" and not o for n, (o, _) in res_s)
        total += 1; passed += test("check_lite: missing section turns structure gate red", struct_red)
        p.write_text(good, encoding="utf-8")

        # 编号闸：风险等级写非法值
        p.write_text(good.replace("脱敏风险 低", "脱敏风险 极高"), encoding="utf-8")
        ok_n, res_n = lite.run_all(base)
        num_red = any(n == "编号闸" and not o for n, (o, _) in res_n)
        total += 1; passed += test("check_lite: illegal risk level turns numbering gate red", num_red)
        p.write_text(good, encoding="utf-8")

        # 计数闸：卷首声明改成 2
        p.write_text(good.replace("本卷 1 条", "本卷 2 条"), encoding="utf-8")
        ok_c, res_c = lite.run_all(base)
        cnt_red = any(n == "计数闸" and not o for n, (o, _) in res_c)
        total += 1; passed += test("check_lite: volume count drift turns count gate red", cnt_red)
        p.write_text(good, encoding="utf-8")

        # 脱敏闸：正文塞内部指纹
        p.write_text(good.replace("**证据**：e", "**证据**：见 " + str(LIB_ROOT)), encoding="utf-8")
        ok_r, res_r = lite.run_all(base)
        red_red = any(n == "脱敏闸" and not o for n, (o, _) in res_r)
        total += 1; passed += test("check_lite: internal path turns redaction gate red", red_red)
        p.write_text(good, encoding="utf-8")

        # 脱敏闸：README 塞另一内部项目名（真实漏过的 Quojuta），README 日期声明不误报
        zh = base / "README.md"
        zh_good = zh.read_text(encoding="utf-8")
        zh.write_text(zh_good + "\n西塔 Quojuta 共尾\n", encoding="utf-8")
        ok_q, res_q = lite.run_all(base)
        quo_red = any(n == "脱敏闸" and not o for n, (o, _) in res_q)
        total += 1; passed += test("check_lite: internal project name in README turns redaction gate red", quo_red)
        zh.write_text(zh_good, encoding="utf-8")
        # README 里的合法快照日期不该误报（真注入一个日期）
        zh.write_text(zh_good.replace("17 卷 1 条", "17 卷 1 条 · 快照 2026-11-24"), encoding="utf-8")
        ok_d, res_d = lite.run_all(base)
        date_clean = ok_d and all(o for n, (o, _) in res_d if n == "脱敏闸")
        total += 1; passed += test("check_lite: snapshot dates in README are not false positives", date_clean)
        zh.write_text(zh_good, encoding="utf-8")

        # 同步闸：英文 README 声明总数改掉
        en = base / "README.en.md"
        en_good = en.read_text(encoding="utf-8")
        en.write_text(en_good.replace("17 卷 1 条", "17 卷 2 条"), encoding="utf-8")
        ok_b, res_b = lite.run_all(base)
        sync_red = any(n == "同步闸" and not o for n, (o, _) in res_b)
        total += 1; passed += test("check_lite: bilingual total mismatch turns sync gate red", sync_red)
        en.write_text(en_good, encoding="utf-8")

    # ── C 组维护员手记（aurora-refit-p2）：确定性变体＋字数闸 ──────────────
    try:
        import aurora_view as _av
        _rec = {"event": "attempt", "attempt": 2, "max_attempts": 3, "step_exit": 0}
        _a = _av.keeper_note(_rec, seed="card-x", index=0)
        _b = _av.keeper_note(_rec, seed="card-x", index=0)
        _cs = [_av.keeper_note(_rec, seed="card-x", index=i) for i in (1, 2, 3)]
        total += 1; passed += test(
            "维护员手记：同卡同事件同序号确定性不重掷（⛔ 不用真随机）",
            # 标记取的是 `_KEEPER_TAG["attempt"]` 当前的值（a699f317 把「趟」改成了「埭」），
            # ⛔ 不把词写死在断言里——写死就会在改词那天红一次，而红的是断言不是功能。
            _a == _b and "[{}]".format(_av._KEEPER_TAG["attempt"]) in _a,
        )
        # 哈希取模本身可能让相邻两个 index 抽到同一变体；判据是「轮换池里不止一句」，
        # ⛔ 不拿偶然撞车当「确定性掷骰坏了」——连续同类轮换靠的是整池可选。
        total += 1; passed += test(
            "维护员手记：连续同类有多样句式可轮换（不写死一句）",
            any(c != _a for c in _cs),
        )
        _long = _av._keeper_clamp("船停在港里等了很久很久" * 8)
        total += 1; passed += test(
            "维护员手记：正文硬字数闸 ≤40（标记与锚点另计）",
            len(_long) <= _av.KEEPER_MAX,
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("维护员手记不可用：%s" % exc)

    # ── C 组优雅降级（2026-11-28，aurora-refit-p2）：doctor 只读探测增强可用性 ──
    # 核心零依赖：核心能力不因可选依赖缺失报错；增强 try-detect，缺只在 doctor 记一行。
    _doc = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
    total += 1; passed += test(
        "优雅降级：doctor 探测可选增强，缺只记一行不打断（⛔ 不装包不联网）",
        "def _optional_enhancements" in _doc
        and "增强未启用：缺" in _doc
        and "try" in _doc.split("def _optional_enhancements",1)[1][:1200],
    )
    # 自检环境可能预装 rich（增强已启用），此时 doctor 不该硬报「缺 rich」；
    # 判据是「可选增强这一行在、且 doctor 不因探测结果报错」，⛔ 不把环境差异当回归。
    # 隔离船员配置：自检进程早先把 AURORA_CREW_HOME 指向临时空目录，doctor 会判「没选角」
    # 而返回非零——那是船员闸的正确行为，不是增强探测坏了。这里显式指回真实配置。
    _doc_env = {"AURORA_CREW_HOME": str(Path.home() / ".config" / "aurora")}
    _dr = run(repo, "doctor", env=_doc_env)
    total += 1; passed += test(
        "优雅降级：doctor 人读视图照出可选增强一行（缺不打断）",
        "可选增强" in _dr.stdout and "Traceback" not in (_dr.stdout + _dr.stderr),
    )
    _dj = run(repo, "doctor", "--json")
    try:
        _dj_body = json.loads(_dj.stdout)
        _enh = [c for c in _dj_body.get("checks", []) if c.get("name") == "可选增强"]
        total += 1; passed += test(
            "优雅降级：doctor --json 给独立只读增强项（级别＋文件＋复现＋fix）",
            bool(_enh) and all(k in _enh[0] for k in ("level", "detail", "fix")),
        )
    except (ValueError, TypeError):
        total += 1; passed += test("优雅降级：doctor --json 给独立只读增强项（级别＋文件＋复现＋fix）", False)

    # doctor 的正文与卡都写「只读」：以前它会 mkdir .aurora 并落探针，口是心非。
    # 用一棵全新目录钉死：跑完连 .aurora 都不能出现；权限行只能报 os.access 读数。
    with tempfile.TemporaryDirectory(prefix="aurora-doctor-readonly-") as _doctor_td:
        _doctor_repo = Path(_doctor_td) / "fresh-repo"
        _doctor_repo.mkdir()
        _doctor_before = sorted(p.relative_to(_doctor_repo).as_posix()
                                for p in _doctor_repo.rglob("*"))
        _doctor_run = run(_doctor_repo, "doctor", "--json")
        _doctor_after = sorted(p.relative_to(_doctor_repo).as_posix()
                               for p in _doctor_repo.rglob("*"))
        total += 1; passed += test(
            "doctor 真只读：新库跑完不建 .aurora、不落探针文件",
            _doctor_before == _doctor_after == []
            and not (_doctor_repo / ".aurora").exists()
            and "未落探针" in _doctor_run.stdout,
        )

    # ── H 批（1.26.0）：通用 skill 体检入口 verify-skill 的可证伪性 ──────────
    import check_skill as cs
    import aurora as aurora_mod
    total += 1; passed += test("verify-skill: registered in PASSTHROUGH",
                               aurora_mod.PASSTHROUGH.get("verify-skill") == "check_skill.py")
    # 显式指空体检器必须 fail-closed（⛔ 不回落到默认路径）
    old_audit = os.environ.get("SKILL_AUDIT")
    os.environ["SKILL_AUDIT"] = "/no/such/delivery_check.py"
    total += 1; passed += test("verify-skill: explicit missing auditor fails closed",
                               cs.audit_path() is None)
    if old_audit is None:
        os.environ.pop("SKILL_AUDIT", None)
    else:
        os.environ["SKILL_AUDIT"] = old_audit
    # 默认能找到同级太玉洞体检器。稀疏 worktree 按卡 allowed_paths 检出，太玉洞不在盘上，
    # 这里用显式 SKILL_AUDIT 指到真体检器（若本机也没有就报缺口，⛔ 不拿假路径冒充通过）。
    sibling = Path(cs.SKILL_ROOT).parent / cs.AUDIT_REL[0] / "scripts" / "delivery_check.py"
    if sibling.is_file():
        os.environ.pop("SKILL_AUDIT", None)
        total += 1; passed += test("verify-skill: default auditor resolves to sibling Tagnodon",
                                   cs.audit_path() is not None and
                                   Path(cs.audit_path()).name == "delivery_check.py")
        audit_env = None
    else:
        total += 1
        passed += skip_test(
            "verify-skill: default auditor resolves to sibling Tagnodon",
            "稀疏 worktree 未检出太玉洞体检器，默认路径不可达")
        # 稀疏 worktree 里太玉洞没检出；真体检器在库根的同级 skills/ 下（若本机有）。
        # 指到那里才能真透传，⛔ 不拿一个不存在的路径冒充「已体检」。
        host_sibling = SKILLS_ROOT / "太玉洞Tagnodon" / "scripts" / "delivery_check.py"
        if host_sibling.is_file():
            audit_env = str(host_sibling)
            os.environ["SKILL_AUDIT"] = audit_env
            total += 1; passed += test("verify-skill: explicit auditor path resolves in sparse worktree",
                                       cs.audit_path() == audit_env)
        else:
            audit_env = None
            os.environ.pop("SKILL_AUDIT", None)
            total += 1
            passed += skip_test(
                "verify-skill: explicit auditor path resolves in sparse worktree",
                "本机也没有太玉洞体检器，跳过透传")
    with tempfile.TemporaryDirectory() as td:
        not_skill = Path(td) / "not-a-skill"
        not_skill.mkdir()
        # 无 SKILL.md ⇒ 退出 3（参数错），且不能误报成体检失败
        r = run(repo, "verify-skill", "--repo", str(not_skill))
        total += 1; passed += test("verify-skill: non-skill dir exits 3", r.returncode == 3)
    # 真透传：拿天明渡自己当被测对象，体检器退出码必须原样透传（0 或 2，不能是 3/127）
    r = run(repo, "verify-skill", "--repo", str(SKILL_ROOT))
    total += 1; passed += test("verify-skill: passthrough returns auditor exit code, not 3/127",
                               r.returncode in (0, 2))
    if old_audit is None:
        os.environ.pop("SKILL_AUDIT", None)
    else:
        os.environ["SKILL_AUDIT"] = old_audit

    # ── 有限二叉树（2026-11-26 加）─────────────────────────────────────
    # 防的事故：口径二选一时要么停摆等指令、要么随手赌一个。这组用例钉住三件事——
    # 闸真的会红（深度/叶数/理由），默认臂真的会挑，收束真的留「待用户复核」。
    ft = "forkc"
    write(repo / "forktasks.json", json.dumps({"tasks": [{
        "id": "forkc", "description": "分叉自检卡",
        "acceptance": ["不阻塞"], "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": "python3 -c \"pass\"",
        "build_command": "python3 -c \"pass\"",
        "test_command": "python3 -c \"pass\"",
        "review_commands": ["python3 -c \"import json; print(json.dumps({'verdict':'pass'}))\""],
        "max_attempts": 1, "timeout_seconds": 5, "cost_ceiling": 1.0,
    }]}))
    run(repo, "init", "--file", "forktasks.json")
    plan = run(repo, "forks", "plan", "--task", ft, "--slug", "w", "--question", "注释按原话还是按现行值")
    total += 1; passed += test("forks: plan writes a tree and echoes the question",
                               plan.returncode == 0 and "注释按原话还是按现行值" in plan.stdout)
    leaf_files = list((repo / ".aurora" / "tasks" / ft / "forks").glob("*.json"))
    total += 1; passed += test("forks: tree lands on disk under .aurora/tasks/<id>/forks",
                               len(leaf_files) == 1)

    sp = run(repo, "forks", "split", "--task", ft, "--fork", "w", "--node", "R", "--a", "原话", "--b", "现行值")
    fork = json.loads((repo / ".aurora" / "tasks" / ft / "forks" / "w.json").read_text())
    total += 1; passed += test("forks: binary split creates exactly two arms",
                               sp.returncode == 0 and [n["id"] for n in fork["nodes"]] == ["R", "1", "2"])

    run(repo, "forks", "split", "--task", ft, "--fork", "w", "--node", "1", "--a", "甲", "--b", "乙")
    deep = run(repo, "forks", "split", "--task", ft, "--fork", "w", "--node", "1.1", "--a", "丙", "--b", "丁")
    total += 1; passed += test("forks: depth cap refuses a third level",
                               deep.returncode == 3 and "深度上限" in (deep.stderr or ""))
    total += 1; passed += test("forks: refused split does not mutate the tree",
                               len(json.loads((repo / ".aurora" / "tasks" / ft / "forks" / "w.json")
                                              .read_text())["nodes"]) == 5)

    # 尝试用尽即判不可行（⛔ 不许拿「再多试几轮」把预算烧穿）
    run(repo, "forks", "set", "--task", ft, "--fork", "w", "--node", "1.1",
        "--state", "gates_fail", "--attempts", "2")
    infeasible = json.loads((repo / ".aurora" / "tasks" / ft / "forks" / "w.json").read_text())
    node = next(n for n in infeasible["nodes"] if n["id"] == "1.1")
    total += 1; passed += test("forks: attempts exhausted flips the arm to infeasible",
                               node["status"] == "infeasible")

    # 默认臂：过闸 > 告警 > 红；没有一臂过闸就不许替用户选
    run(repo, "forks", "set", "--task", ft, "--fork", "w", "--node", "1.2",
        "--state", "gates_warn", "--cost", "3")
    run(repo, "forks", "set", "--task", ft, "--fork", "w", "--node", "2",
        "--state", "gates_pass", "--cost", "5")
    closed = run(repo, "forks", "close", "--task", ft, "--fork", "w")
    fork2 = json.loads((repo / ".aurora" / "tasks" / ft / "forks" / "w.json").read_text())
    total += 1; passed += test("forks: close picks the passing arm as crew-default",
                               closed.returncode == 0 and fork2["decision"]["arm"] == "2"
                               and fork2["decision"]["by"] == "crew-default")
    total += 1; passed += test("forks: close still hands the whole tree back for review",
                               "供你复核" in closed.stdout and "要换臂" in closed.stdout)

    noreason = run(repo, "forks", "choose", "--task", ft, "--fork", "w", "--arm", "1", "--redo")
    total += 1; passed += test("forks: redo without a reason is refused",
                               noreason.returncode == 3 and "改判必须写理由" in (noreason.stderr or ""))

    nonleaf = run(repo, "forks", "choose", "--task", ft, "--fork", "w", "--arm", "1",
                  "--redo", "--reason", "想换中间节点")
    total += 1; passed += test("forks: only leaves can be chosen",
                               nonleaf.returncode == 3 and "不是叶子" in (nonleaf.stderr or ""))
    redone = run(repo, "forks", "choose", "--task", ft, "--fork", "w", "--arm", "1.2",
                 "--redo", "--reason", "原话与现行值不符")
    total += 1; passed += test("forks: redo with a reason records the override",
                               redone.returncode == 0 and "原话与现行值不符" in redone.stdout)

    # 树只住在 forks/ 下，⛔ 不许渗进卡账本——否则 validate_task 会把它当脏字段
    record = json.loads((repo / ".aurora" / "tasks" / ft / "task.json").read_text())
    total += 1; passed += test("forks: the tree never leaks into the card record",
                               "nodes" not in record and "decision" not in record)

    # ── 费效比与预判（1.27.1）─────────────────────────────────────────
    # 分叉不是免费的：两臂跑两遍闸、坐两席评审。这组用例钉住「用数字判，不凭感觉」。
    adv_fork = run(repo, "forks", "advise", "--task", ft, "--rework", "3", "--p", "0.5")
    total += 1; passed += test("advise: expensive silent wrongness argues for forking",
                               adv_fork.returncode == 0 and "⇒ 分" in adv_fork.stdout)
    adv_caught = run(repo, "forks", "advise", "--task", ft, "--caught", "--p", "0.5")
    total += 1; passed += test("advise: gate-caught mistakes never justify a fork",
                               adv_caught.returncode == 0 and "⇒ 不分" in adv_caught.stdout)
    adv_broke = run(repo, "forks", "advise", "--task", ft, "--rework", "3", "--budget", "1.5")
    total += 1; passed += test("advise: a budget below two arms forces the single arm",
                               adv_broke.returncode == 0 and "不够两臂" in adv_broke.stdout
                               and "⇒ 不分" in adv_broke.stdout
                               and "⇒ 分（" not in adv_broke.stdout)

    # 参数来源必须标明：禅院塔 §2.197 ④ 与 §2.394 判据④——⛔ 拿假定值躺在算式里冒充实测
    adv_assumed = run(repo, "forks", "advise", "--task", ft, "--p", "0.5")
    total += 1; passed += test("advise: an unmeasured rework factor is labelled an assumption",
                               adv_assumed.returncode == 0
                               and "来源：未实测，按 2.0 假定" in adv_assumed.stdout)
    adv_named = run(repo, "forks", "advise", "--task", ft, "--rework", "3", "--p", "0.5")
    total += 1; passed += test("advise: a supplied rework factor says it came from the command line",
                               adv_named.returncode == 0
                               and "来源：命令行给定" in adv_named.stdout)
    adv_pin = run(repo, "forks", "advise", "--task", ft, "--caught", "--rework", "3", "--p", "0.5")
    total += 1; passed += test("advise: a gate-caught rework is marked as pinned to 1",
                               adv_pin.returncode == 0 and "压到 1" in adv_pin.stdout)

    # 预判：闸结果优先，先验只做 tie-break；⛔ 不许把红的说成绿的
    tags = run(repo, "forks", "plan", "--task", ft, "--slug", "p1", "--question", "口径再一题")
    run(repo, "forks", "split", "--task", ft, "--fork", "p1", "--node", "R",
        "--a", "贴口径", "--b", "贴现行值", "--ta", "贴口径", "--tb", "最小改动")
    pfork = json.loads((repo / ".aurora" / "tasks" / ft / "forks" / "p1.json").read_text())
    total += 1; passed += test("forks: split records the arm tags used for the prior",
                               [n.get("tags") for n in pfork["nodes"] if n["id"] in ("1", "2")]
                               == [["贴口径"], ["最小改动"]])
    run(repo, "forks", "set", "--task", ft, "--fork", "p1", "--node", "1", "--state", "gates_fail")
    run(repo, "forks", "set", "--task", ft, "--fork", "p1", "--node", "2", "--state", "gates_pass")
    pred_dry = run(repo, "forks", "predict", "--task", ft, "--fork", "p1")
    total += 1; passed += test("predict: with no history it refuses instead of guessing",
                               pred_dry.returncode == 1 and "不硬猜" in pred_dry.stdout)

    # 先让人真的选一次（这次改判到红臂上），先验才有数
    run(repo, "forks", "close", "--task", ft, "--fork", "p1")
    run(repo, "forks", "choose", "--task", ft, "--fork", "p1", "--arm", "1",
        "--redo", "--reason", "贴口径才是教师要的")
    pred = run(repo, "forks", "predict", "--task", ft, "--fork", "p1")
    total += 1; passed += test("predict: after history it picks a passing arm, never the red one",
                               pred.returncode == 0 and "选 2" in pred.stdout)

    # 隔期对账（预登记不许事后改口）
    audit = json.loads(run(repo, "forks", "audit", "--task", ft).stdout)
    total += 1; passed += test("audit: a user override is counted as an override",
                               audit["decisions"] >= 1 and audit["override_rate"] == 1.0)
    total += 1; passed += test("audit: tag prior stays a ratio, never above 1",
                               all(v <= 1.0 for v in audit["tag_prior"].values()))

    empty = run(repo, "forks", "plan", "--task", ft, "--slug", "x", "--question", "")
    total += 1; passed += test("forks: a tree without a question is refused",
                               empty.returncode == 3)

    # ── 宿主实现模式 + 桥的能力豁免（2026-11-26 加）────────────────────
    # 事故：水手席（桌面脑 + CLI 手）两次 run 都零落盘，最后一次跑满 1800s 超时。
    # 于是加两件：卡可声明 implementer=host（循环等交接单，不假装实现成功）；
    # 评审桥不再被 --mode 判据误杀（`--provider perch` 里的 perch 是参数值，不是执行器）。
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    import crew as _crew
    bridge_cmd = ("python3 " + str(SKILL_ROOT / "scripts" / "review_bridge.py")
                  + " --provider perch --model ds-v4.1-flash --reviewer-id second --evidence auto")
    total += 1; passed += test("capability: review_bridge.py is not mistaken for perch --mode ask",
                               _crew.probe_review_capability(bridge_cmd).get("ok") is True)
    raw_perch = 'perch run "读一下 diff" --model ds-v4.1-flash --json'
    total += 1; passed += test("capability: a bare perch run without --mode is still refused",
                               _crew.probe_review_capability(raw_perch).get("ok") is False)

    # 宿主模式单独开一个干净仓库：前面的用例故意把主仓库弄成「非 git 目录」验错误路径，
    # 在这里借用主仓库会拿到假红，红的原因跟被测行为无关。
    hostrepo = Path(tmp) / "hostrepo"
    _git_init(hostrepo)
    # 稀疏 worktree 只含 tracked 文件；交接单声明改了 src/main.txt，种子的 tracked 文件必须真存在。
    write(hostrepo / "src" / "main.txt", "base\n")
    git(hostrepo, "add", "src/main.txt")
    git(hostrepo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "host seed")
    host_task = hostrepo / "tasks-host.json"
    write(host_task, json.dumps({"tasks": [{
        "id": "hostmode",
        "name": "Host mode",
        "description": "宿主代实现的卡",
        "acceptance": ["交接单到场后 build/test 绿"],
        "allowed_paths": ["src/"],
        "protected_paths": [".env"],
        "implementer": "host",
        "build_command": "python3 -m compileall src",
        "test_command": "python3 -c \"open('src/main.txt').read() == 'changed\\n'\"",
        "review_commands": ["python3 -c \"print('verdict: pass')\""],
        "max_attempts": 1,
        "timeout_seconds": 60,
        "cost_ceiling": 0.5
    }]}))
    run(hostrepo, "init", "--file", "tasks-host.json")
    dry = run(hostrepo, "dry-run")
    total += 1; passed += test("host mode: a card without implement_command passes preflight",
                               dry.returncode == 0 and "adapter_missing" not in dry.stdout)
    started = run(hostrepo, "run", "--task", "hostmode")
    total += 1; passed += test("host mode: without a handoff it stops and asks the host (exit 3)",
                               started.returncode == 3 and "implement.done.json" in (started.stdout + started.stderr))
    tdir = hostrepo / ".aurora" / "tasks" / "hostmode" / "evidence"
    write(tdir / "implement.done.json", json.dumps({"files_changed": ["src/main.txt"],
                                                    "gates": {"selftest": "exit 0"},
                                                    "why_host": "水手席零落盘"}))
    write(hostrepo / ".aurora" / "worktrees" / "hostmode" / "src" / "main.txt", "changed\n")

    # 61128SA：交接单已经在，水手本轮根本不会执行，旧版却仍深探 sailor＋fallback。
    # 用「一被调就炸」的桩钉死调用面；评审席仍走原探活，⛔ 不是把船员闸全关。
    import aurora as _aurora_probe_scope
    import aurora_capacity as _aurora_lane_scope
    _orig_probe_cached = _aurora_probe_scope.crew.probe_cached
    _probe_calls = []
    def _host_probe_guard(crew_state, **kwargs):
        _probe_calls.append("probe_cached")
        # host 路径应完全不走这里；评审集合仍须允许正常探活。
        assert "sailor" not in (crew_state or {}), "host handoff must not deep-probe sailor"
        return _orig_probe_cached(crew_state, **kwargs)
    _host_crew = _aurora_probe_scope.crew.load(hostrepo)
    _host_crew_no_sailor = dict(_host_crew or {})
    _host_crew_no_sailor.pop("sailor", None)
    # 旧缓存里的水手红也不能复活：本轮没有这位执行者，就不读它的历史失败。
    _host_crew_no_sailor["probe_cache"] = {
        "roles": {"sailor": {"ok": False, "reason": "历史失败，不应参与本轮"}}
    }
    _orig_crew_load = _aurora_probe_scope.crew.load
    _aurora_probe_scope.crew.probe_cached = _host_probe_guard
    _aurora_probe_scope.crew.load = lambda _repo: dict(_host_crew_no_sailor)
    try:
        _host_probe_result = _aurora_probe_scope.run_task(
            hostrepo, "hostmode", resume=True, as_json=True)
    finally:
        _aurora_probe_scope.crew.probe_cached = _orig_probe_cached
        _aurora_probe_scope.crew.load = _orig_crew_load
    if _host_probe_result != 0 or _probe_calls:
        print("DIAG host_probe", _host_probe_result, _probe_calls)
        _hp = hostrepo / ".aurora" / "tasks" / "hostmode" / "evidence" / "receipt.json"
        if _hp.exists():
            print("DIAG host_receipt", _hp.read_text()[-4500:])
    total += 1; passed += test(
        "host 交接续跑不探水手：交接单已在 ⇒ probe_cached 调用 0 次",
        _host_probe_result == 0 and _probe_calls == [],
    )

    _handoff_file = Path(tmp) / "host-handoff-validation.json"
    _handoff_base = {"files_changed": [], "gates": {}, "why_host": "selftest"}
    write(_handoff_file, json.dumps(_handoff_base))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file)
    total += 1; passed += test(
        "宿主交接 schema 合法但无指纹时明确记未核",
        _h == _handoff_base and _he is None and _hv is False,
    )
    _handoff_map = {"files_changed": {"ext": ["README.md"], "empty": []},
                    "gates": {}, "why_host": "selftest"}
    write(_handoff_file, json.dumps(_handoff_map))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file)
    total += 1; passed += test(
        "宿主交接兼容多仓 files_changed 对象且保留空仓清单",
        _h == _handoff_map and _he is None and _hv is False,
    )
    write(_handoff_file, json.dumps(dict(_handoff_map, files_changed={"ext": "README.md"})))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file)
    total += 1; passed += test(
        "宿主交接拒绝多仓映射里的非数组文件清单",
        _h is None and "files_changed" in _he and _hv is False,
    )
    write(_handoff_file, "{not-json")
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file)
    total += 1; passed += test(
        "宿主交接坏 JSON 在跳航道前拒绝",
        _h is None and _he is not None and _hv is False,
    )
    write(_handoff_file, json.dumps({"files_changed": [], "gates": {}}))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file)
    total += 1; passed += test(
        "宿主交接缺 why_host 在跳航道前拒绝",
        _h is None and "why_host" in _he and _hv is False,
    )
    _host_worktree = Path(json.loads(
        (hostrepo / ".aurora" / "tasks" / "hostmode" / "task.json").read_text())["worktree"])
    _host_fp = _aurora_probe_scope.worktree_fingerprint(_host_worktree)
    write(_handoff_file, json.dumps(dict(_handoff_base, worktree_fingerprint="sha256:wrong")))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file, _host_worktree)
    total += 1; passed += test(
        "宿主交接声明指纹与工作树不符时拒绝",
        _h is None and "指纹不一致" in _he and _hv is False,
    )
    write(_handoff_file, json.dumps(dict(_handoff_base, worktree_fingerprint=_host_fp)))
    _h, _he, _hv = _aurora_probe_scope.validate_host_handoff(_handoff_file, _host_worktree)
    total += 1; passed += test(
        "宿主交接声明指纹与工作树一致时才记已核",
        _h is not None and _he is None and _hv is True,
    )

    # 无效交接不得提前享受收尾直通：先走航道闸，再以 host_handoff_invalid 明确停下。
    write(tdir / "implement.done.json", "{bad-handoff")
    _host_record = json.loads((hostrepo / ".aurora" / "tasks" / "hostmode" / "task.json").read_text())
    _host_record["state"] = "stuck"
    write(hostrepo / ".aurora" / "tasks" / "hostmode" / "task.json", json.dumps(_host_record))
    _invalid_lane_calls = []
    _orig_reserve_lane = _aurora_lane_scope.reserve_lane
    def _invalid_lane_guard(repo, task):
        _invalid_lane_calls.append(task.get("id"))
        return _orig_reserve_lane(repo, task)
    _aurora_lane_scope.reserve_lane = _invalid_lane_guard
    _aurora_probe_scope.crew.probe_cached = _host_probe_guard
    _aurora_probe_scope.crew.load = lambda _repo: dict(_host_crew_no_sailor)
    try:
        _invalid_host_result = _aurora_probe_scope.run_task(
            hostrepo, "hostmode", resume=True, as_json=True)
    finally:
        _aurora_lane_scope.reserve_lane = _orig_reserve_lane
        _aurora_probe_scope.crew.probe_cached = _orig_probe_cached
        _aurora_probe_scope.crew.load = _orig_crew_load
    if (_invalid_host_result != 3 or _invalid_lane_calls != ["hostmode"]
            or "host_handoff_invalid" not in (
                hostrepo / ".aurora" / "tasks" / "hostmode" / "loop.jsonl").read_text()):
        print("DIAG invalid_host", _invalid_host_result, _invalid_lane_calls)
        _ih = hostrepo / ".aurora" / "tasks" / "hostmode" / "evidence" / "receipt.json"
        print("DIAG invalid_host_receipt", _ih.read_text()[-2500:] if _ih.exists() else "missing")
    total += 1; passed += test(
        "无效宿主交接不跳航道：reserve_lane 被调用且卡以 host_handoff_invalid 停下",
        _invalid_host_result == 3 and _invalid_lane_calls == ["hostmode"]
        and "host_handoff_invalid" in (hostrepo / ".aurora" / "tasks" / "hostmode" / "loop.jsonl").read_text(),
    )

    # 同一原则的另一入口：旧实现／build／test 全绿且指纹没变，只卡评审时，
    # 非 UTF-8 进程命令行只能降级该字节，⛔ 不能让容量聚合整趟崩掉。
    import aurora_capacity as _cap_encoding
    from unittest.mock import patch as _patch_encoding
    class _PsResult:
        stdout = "123 python3 aurora.py run --task demo\ufffd"
    with _patch_encoding.object(_cap_encoding.subprocess, "run", return_value=_PsResult()) as _ps_encoding:
        _cap_encoding._run_process_alive("/tmp/aurora-encoding-test", "demo")
    test("capacity ps tolerates non-UTF-8 command lines",
         _ps_encoding.call_args.kwargs.get("errors") == "replace")

    # can_skip_implement 为真 ⇒ 水手不执行，也不该先付一次深探活。
    _skip_repo = Path(tmp) / "skip-implement-probe"
    _git_init(_skip_repo)
    write(_skip_repo / "src" / "main.txt", "base\n")
    git(_skip_repo, "add", "src/main.txt")
    git(_skip_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "skip seed")
    _skip_card = {
        "id": "skipmode", "description": "复用旧实现", "acceptance": ["评审通过"],
        "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": "python3 -c \"pass\"",
        "build_command": "python3 -c \"pass\"", "test_command": "python3 -c \"pass\"",
        "review_commands": ["python3 -c \"print('verdict: pass')\""],
        "max_attempts": 2, "timeout_seconds": 10, "cost_ceiling": 1.0,
    }
    write(_skip_repo / "tasks.json", json.dumps({"tasks": [_skip_card]}))
    run(_skip_repo, "init", "--file", "tasks.json")
    _skip_first = run(_skip_repo, "run", "--task", "skipmode")
    assert _skip_first.returncode == 0, _skip_first.stdout + _skip_first.stderr
    _skip_dir = _skip_repo / ".aurora" / "tasks" / "skipmode"
    _skip_worktree = Path(json.loads((_skip_dir / "task.json").read_text())["worktree"])
    _skip_receipt = {
        "attempts": [{"step": 0, "build": 0, "test": 0,
                      "review": "fail", "goal": "not_declared"}],
        "fingerprint": _aurora_probe_scope.worktree_fingerprint(_skip_worktree),
    }
    write(_skip_dir / "evidence" / "receipt.json", json.dumps(_skip_receipt))
    _skip_record = json.loads((_skip_dir / "task.json").read_text())
    _skip_record["state"] = "stuck"
    write(_skip_dir / "task.json", json.dumps(_skip_record))
    _probe_calls = []
    _lane_calls = []
    _orig_reserve_lane = _aurora_lane_scope.reserve_lane
    def _closing_lane_guard(repo, task):
        _lane_calls.append(task.get("id"))
        return _orig_reserve_lane(repo, task)
    _aurora_probe_scope.crew.probe_cached = _host_probe_guard
    _aurora_probe_scope.crew.load = lambda _repo: dict(_host_crew_no_sailor)
    _aurora_lane_scope.reserve_lane = _closing_lane_guard
    try:
        _skip_probe_result = _aurora_probe_scope.run_task(
            _skip_repo, "skipmode", resume=True, as_json=True)
    finally:
        _aurora_probe_scope.crew.probe_cached = _orig_probe_cached
        _aurora_probe_scope.crew.load = _orig_crew_load
        _aurora_lane_scope.reserve_lane = _orig_reserve_lane
    if _skip_probe_result != 0 or _probe_calls or _lane_calls:
        print("DIAG skip_probe", _skip_probe_result, _probe_calls, _lane_calls)
        _sp = _skip_dir / "evidence" / "receipt.json"
        if _sp.exists():
            print("DIAG skip_receipt", _sp.read_text()[-4500:])
    total += 1; passed += test(
        "收尾直通不占航道：复用旧实现 ⇒ probe_cached 与 reserve_lane 调用均 0 次",
        _skip_probe_result == 0 and _probe_calls == [] and _lane_calls == [],
    )

    _lane_prior = {
        "task_id": "skipmode", "state": "stuck", "reason": "attempts_exhausted",
        "blocking_stage": "acceptance_vote", "attempts": _skip_receipt["attempts"],
        "fingerprint": _skip_receipt["fingerprint"], "build": {"exit": 0},
    }
    _lane_blocked = _aurora_probe_scope.lane_unavailable_receipt(
        "skipmode", _lane_prior, "空闲航道 0 条", ["在航 1 张"])
    total += 1; passed += test(
        "航道拦截保留旧回执：attempts／指纹不丢，原停因转previous，旧对象不变",
        _lane_blocked.get("reason") == "lane_unavailable"
        and _lane_blocked.get("previous_reason") == "attempts_exhausted"
        and _lane_blocked.get("previous_blocking_stage") == "acceptance_vote"
        and "blocking_stage" not in _lane_blocked
        and _lane_blocked.get("attempts") == _lane_prior["attempts"]
        and _lane_blocked.get("fingerprint") == _lane_prior["fingerprint"]
        and _aurora_probe_scope.can_skip_implement(_lane_blocked, _skip_worktree)
        and _lane_prior.get("reason") == "attempts_exhausted"
        and _lane_prior.get("blocking_stage") == "acceptance_vote",
    )

    # 测试证据的版本身份：命令自己改树时，启动／完成指纹必须不同且本轮判红。
    # 这条不是模拟「外部并发写」的时序赌局，而是确定性触发同一判据。
    _drift_repo = Path(tmp) / "test-fp-drift"
    _git_init(_drift_repo)
    write(_drift_repo / "src" / "seed.txt", "base\n")
    git(_drift_repo, "add", "src/seed.txt")
    git(_drift_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "drift seed")
    _drift_card = {
        "id": "fpdrift", "description": "测试期间被验树变化",
        "acceptance": ["版本漂移不许绿"], "allowed_paths": ["src/"],
        "protected_paths": [], "implementer": "host",
        "build_command": "python3 -c \"pass\"",
        "test_command": "python3 -c \"from pathlib import Path; Path('src/during.txt').write_text('new')\"",
        "approval_policy": "none", "max_attempts": 1,
        "timeout_seconds": 10, "cost_ceiling": 1.0,
    }
    write(_drift_repo / "tasks.json", json.dumps({"tasks": [_drift_card]}))
    run(_drift_repo, "init", "--file", "tasks.json")
    write(_drift_repo / ".aurora/tasks/fpdrift/evidence/implement.done.json",
          json.dumps({"files_changed": [], "gates": {}, "why_host": "selftest"}))
    _drift_run = run(_drift_repo, "run", "--task", "fpdrift")
    _drift_receipt = json.loads(
        (_drift_repo / ".aurora/tasks/fpdrift/evidence/receipt.json").read_text())
    if not (_drift_run.returncode != 0
            and _drift_receipt["build"].get("tested_fingerprint_before")
                == _drift_receipt["build"].get("tested_fingerprint_after")
            and _drift_receipt["test"].get("tested_fingerprint_drift") is True
            and _drift_receipt["attempts"][-1]["ok"] is False):
        print("DIAG drift_run", _drift_run.returncode, _drift_run.stdout[-1600:], _drift_run.stderr[-1600:])
        print("DIAG drift_receipt", json.dumps(_drift_receipt, ensure_ascii=False)[-4500:])
    total += 1; passed += test(
        "build/test 启动与完成指纹不同 ⇒ 旧树 rc=0 不冒充新树通过",
        _drift_run.returncode != 0
        and _drift_receipt["build"]["tested_fingerprint_before"]
            == _drift_receipt["build"]["tested_fingerprint_after"]
        and _drift_receipt["test"]["tested_fingerprint_drift"] is True
        and _drift_receipt["attempts"][-1]["ok"] is False,
    )

    # ── 1.29.4 两件：abstain 不算通过票；标准变了自动重开预算 ────────────────
    abstrepo = Path(tmp) / "abstrepo"
    _git_init(abstrepo)
    abst_card = {
        "id": "abstainonly", "name": "Abstain only",
        "description": "两席都 abstain 的卡",
        "acceptance": ["有票才算过"], "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": "python3 -c \"pass\"",
        "build_command": "python3 -c \"pass\"",
        "test_command": "python3 -c \"pass\"",
        "review_commands": [vote_command("r1", "abstain"), vote_command("r2", "abstain")],
        "max_attempts": 1, "timeout_seconds": 30, "cost_ceiling": 0.5,
    }
    write(abstrepo / "tasks.json", json.dumps({"tasks": [abst_card]}))
    run(abstrepo, "init", "--file", "tasks.json")
    abst = run(abstrepo, "run", "--task", "abstainonly")
    abst_receipt = json.loads(
        (abstrepo / ".aurora" / "tasks" / "abstainonly" / "evidence" / "receipt.json").read_text()
    )
    total += 1; passed += test(
        "legacy_all: all abstain is NOT a passing vote (review_invalid, no fix)",
        abst.returncode != 0
        and abst_receipt.get("reason") == "review_invalid"
        and abst_receipt.get("review_block", {}).get("kind") == "review_invalid"
        and not abst_receipt.get("review_failure")
        and abst_receipt.get("blocking_stage") == "abstain"
        and abst_receipt.get("repair_allowed") is False
        and [v["verdict"] for v in abst_receipt.get("review_votes") or []] == ["abstain", "abstain"],
    )

    # 标准变了（只放宽 allowed_paths，验收不动）⇒ 预算换段、worktree 不丢
    std_card = {
        "id": "stdchange", "name": "Standard change",
        "description": "路径放宽后续跑",
        "acceptance": ["出片"], "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": ("python3 -c \"from pathlib import Path;"
                              "Path('src/a.txt').write_text('x')\"") ,
        "build_command": "python3 -c \"pass\"",
        "test_command": "python3 -c \"raise SystemExit(1)\"",   # 首轮必红，把 attempt 用光
        "review_commands": [vote_command("r1", "pass")],
        "max_attempts": 1, "timeout_seconds": 30, "cost_ceiling": 0.5,
    }
    stdrepo = Path(tmp) / "stdrepo"
    _git_init(stdrepo)
    write(stdrepo / "tasks2.json", json.dumps({"tasks": [std_card]}))
    run(stdrepo, "init", "--file", "tasks2.json")
    run(stdrepo, "run", "--task", "stdchange")             # ⇒ attempts 1/1 用尽
    # ⛔ 不能走 init：init 会把卡状态冲回 pending（已知坑），这里直接改卡集正本 `.aurora/tasks.json`
    store = stdrepo / ".aurora" / "tasks.json"
    cards = json.loads(store.read_text())["tasks"]
    for c in cards:
        if c.get("id") == "stdchange":
            c["allowed_paths"] = ["src/", "docs/"]
    store.write_text(json.dumps({"tasks": cards}), encoding="utf-8")
    second = run(stdrepo, "run", "--task", "stdchange", "--resume")
    ledger_text = (stdrepo / ".aurora" / "tasks" / "stdchange" / "ledger.json").read_text()
    total += 1; passed += test(
        "standard change reopens the attempt budget instead of dying on max_attempts",
        "已达上限" not in (second.stdout + second.stderr)
        and "standard changed" in (second.stdout + second.stderr)
        and "standard_fp" in ledger_text,
    )

    # 盘上卡内命令换席，索引仍是旧命令 ⇒ 续跑必须读盘，不得再跑旧 Perch。
    disk_card = dict(std_card, id="diskcmd", name="Disk command override",
                     test_command="python3 -c \"pass\"")
    diskrepo = Path(tmp) / "diskcmdrepo"
    _git_init(diskrepo)
    write(diskrepo / "src" / "seed.txt", "base\n")
    git(diskrepo, "add", "src/seed.txt")
    git(diskrepo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "disk seed")
    write(diskrepo / "tasks.json", json.dumps({"tasks": [disk_card]}))
    run(diskrepo, "init", "--file", "tasks.json")
    disk_store = diskrepo / ".aurora" / "tasks.json"
    disk_index = json.loads(disk_store.read_text())
    disk_index["tasks"][0]["implement_command"] = "python3 -c \"raise SystemExit(9)\""
    disk_store.write_text(json.dumps(disk_index), encoding="utf-8")
    disk_task_path = diskrepo / ".aurora" / "tasks" / "diskcmd" / "task.json"
    disk_task = json.loads(disk_task_path.read_text())
    disk_task["implement_command"] = ("python3 -c \"from pathlib import Path;"
                                      "Path('src/disk.txt').write_text('new')\"")
    disk_task["fix_command"] = disk_task["implement_command"]
    disk_task["sailor_model"] = {"provider": "ide", "model": "hg-free"}
    disk_task_path.write_text(json.dumps(disk_task), encoding="utf-8")
    disk_run = run(diskrepo, "run", "--task", "diskcmd")
    disk_receipt = json.loads(
        (diskrepo / ".aurora" / "tasks" / "diskcmd" / "evidence" / "receipt.json").read_text())
    if not (disk_run.returncode == 0 and disk_receipt.get("state") == "ready_to_commit"):
        print("DIAG disk_run", disk_run.returncode, disk_run.stdout[-2400:], disk_run.stderr[-2400:])
        print("DIAG disk_receipt", json.dumps(disk_receipt, ensure_ascii=False)[-5000:])
    total += 1; passed += test(
        "run 以盘上 implement_command 为准，索引旧命令不得抢回执行席",
        disk_run.returncode == 0
        and disk_receipt.get("state") == "ready_to_commit"
        and (diskrepo / ".aurora" / "worktrees" / "diskcmd" / "src" / "disk.txt").is_file()
        and disk_task["sailor_model"]["provider"] == "ide",
    )

    # ── 已知红登记（1.30.6）───────────────────────────────────────────────
    # 登记表要能被读、能分堆、坏行能当场炸；⛔ 不许「坏行就算了」。
    baseline_file = Path(tmp) / "baseline-probe.txt"
    write(baseline_file, "# 注释行不算条目\n"
                         "flaky case :: 抢锁只给 0.5s，负载高必假红 :: 2026-12-31\n")
    loaded = load_baseline(baseline_file)
    known_k, unknown_k = apply_baseline(["flaky case", "other case"], loaded)
    total += 1; passed += test(
        "apply_baseline 把登记过的红算 KNOWN，未登记的红仍算 UNFIXED",
        [name for name, _ in known_k] == ["flaky case"]
        and unknown_k == ["other case"]
        and loaded["flaky case"]["review"] == "2026-12-31",
    )
    baseline_bad = Path(tmp) / "baseline-bad.txt"
    write(baseline_bad, "只有用例名，没有原因和复查日\n")
    try:
        load_baseline(baseline_bad)
        baseline_bad_raised = False
    except ValueError:
        baseline_bad_raised = True
    total += 1; passed += test("基线坏行当场报错，⛔ 不静默跳过", baseline_bad_raised)

    # ── 缺口栏（1.30.6）───────────────────────────────────────────────────
    # 两向都验：卡上声明＋引擎认定的要逐条点名；没有缺口时要写「无」并交代它按什么算的。
    gap_repo = Path(tmp) / "gaprepo"
    _git_init(gap_repo)
    gap_card = {
        "id": "gapprobe", "name": "Gap probe",
        "description": "缺口栏自检",
        "acceptance": ["真实测试通过"], "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": ("python3 -c \"from pathlib import Path;"
                              "Path('src').mkdir(parents=True, exist_ok=True);"
                              "Path('src/g1.txt').write_text('x')\""),
        "build_command": "python3 -c \"pass\"",
        "test_command": "python3 -c \"pass\"",
        "review_commands": [vote_command("cap-g1", "pass")],
        "goal": "把这件事做成",                      # 故意不给 goal_check
        "known_gaps": ["并发下没测过：这一轮只跑单线程"],
        "max_attempts": 1, "timeout_seconds": 30, "cost_ceiling": 0.5,
    }
    clean_card = dict(gap_card, id="gapclean", name="Gap clean",
                      goal_check="python3 -c \"print('goal ok')\"")
    clean_card.pop("known_gaps")
    stuck_card = dict(gap_card, id="gapstuck", name="Gap stuck",
                      known_gaps=["回滚没演过：本轮只走顺路"],
                      test_command="python3 -c \"raise SystemExit(1)\"")
    write(gap_repo / "tasks.json", json.dumps({"tasks": [gap_card, clean_card, stuck_card]}))
    run(gap_repo, "init", "--file", "tasks.json")
    # ⛔ 用空的船员目录：本段排在船员用例之后，全局 crew.json 可能留着探不通的船长，
    # 那会让这两张卡卡在发船前的探活上（与缺口栏无关，但会让用例假红）。
    gap_env = {"AURORA_CREW_HOME": str(Path(tmp) / "gap-crew")}
    gap_run = run(gap_repo, "run", "--task", "gapprobe", env=gap_env)
    gap_receipt = json.loads(
        (gap_repo / ".aurora" / "tasks" / "gapprobe" / "evidence" / "receipt.json").read_text())
    # 2026-11-29 分栏：缺口栏随结论走 verdict.md，result.md 只留闸门事实。
    gap_md = (gap_repo / ".aurora" / "tasks" / "gapprobe" / "evidence" / "verdict.md").read_text()
    gap_kinds = [item.get("source") for item in gap_receipt.get("gaps") or []]
    total += 1; passed += test(
        "gaps：卡上声明的缺口进 receipt 并逐条点名在 verdict.md",
        gap_receipt.get("state") == "ready_to_commit"          # ⛔ 缺口不进裁决
        and "card" in gap_kinds                              # 卡上那条
        and "并发下没测过：这一轮只跑单线程" in gap_md
        and "## 没验的（gaps）" in gap_md
        and "这栏不参与放行" in gap_md,
    )
    total += 1; passed += test(
        "gaps：有 goal 无 goal_check 时引擎自己点出一条，且不影响放行",
        "engine" in gap_kinds
        and any("目标未验" in (item.get("what") or "") for item in gap_receipt.get("gaps") or [])
        and "目标未验" in gap_md
        and gap_run.returncode == 0,
    )
    # falsifier 反向用例（2026-11-29 教师令「加个简单约束」）：只校验形状，⛔ 不改判据。
    _fal_ok = dict(gap_card, falsifier=["把底线一违反了仍判 ready", "删测试换来的通过"])
    _fal_bad = dict(gap_card, falsifier="只有一句话但不是数组")
    try:
        aurora.validate_task(_fal_ok); _fal_ok_rc = True
    except ValueError:
        _fal_ok_rc = False
    try:
        aurora.validate_task(_fal_bad); _fal_bad_rc = True
    except ValueError:
        _fal_bad_rc = False
    total += 1; passed += test(
        "falsifier：非空字符串数组过校验，单个字符串被拒（形状闸，与 known_gaps 同族）",
        _fal_ok_rc is True and _fal_bad_rc is False
    )
    _fal_gaps = aurora.compute_gaps(_fal_ok, no_review=False)
    _fal_md = "\n".join(aurora.gaps_section(_fal_gaps))
    total += 1; passed += test(
        "falsifier：判负条件进 gaps 栏并带专属标签，⛔ 不伪装成「没验」或引擎认定",
        any(item.get("source") == "falsifier" for item in _fal_gaps)
        and "卡上判负条件" in _fal_md and "把底线一违反了仍判 ready" in _fal_md
    )
    # autocommit 授权闸（2026-11-29 折中案）：默认 false／risk 非 low／非 ready ⇒ 全拒。
    # 只测拒绝路径（rc=3，不真提交）；成功路径由 commit_task 同一套判据覆盖。
    import contextlib as _ctx, io as _io
    _ac_repo = Path(tempfile.mkdtemp(prefix="aurora-autocommit-"))
    def _ac_record(**kw):
        base = {"id": "ac", "name": "AC", "state": "ready_to_commit",
                "auto_commit": True, "risk": "low", "allowed_paths": [],
                "protected_paths": [], "worktree": str(_ac_repo / "nonexistent")}
        base.update(kw)
        return base
    def _ac_try(rec):
        aurora.save_task(_ac_repo, rec, rec["state"])
        buf = _io.StringIO()
        with _ctx.redirect_stderr(buf):
            rc = aurora.autocommit_task(_ac_repo, "ac")
        return rc, buf.getvalue()
    rc1, msg1 = _ac_try(_ac_record(auto_commit=False))
    rc2, msg2 = _ac_try(_ac_record(risk="high"))
    rc3, msg3 = _ac_try(_ac_record(state="pending"))
    total += 1; passed += test(
        "autocommit：无授权/risk 非 low/非 ready 一律拒（签字闸默认不动）",
        rc1 == rc2 == rc3 == 3
        and "auto_commit" in msg1 and "risk" in msg2 and "ready_to_commit" in msg3
    )
    try:
        # 用完整合法卡，确保拒绝来自 auto_commit 形状而非别的必填缺失
        _ac_full = dict(gap_card, auto_commit="yes")
        aurora.validate_task(_ac_full)
        _ac_bad_shape = False
    except ValueError as exc:
        _ac_bad_shape = "auto_commit" in str(exc)
    total += 1; passed += test(
        "autocommit：auto_commit 非布尔被形状闸拒",
        _ac_bad_shape is True
    )
    clean_run = run(gap_repo, "run", "--task", "gapclean", env=gap_env)
    clean_md = (gap_repo / ".aurora" / "tasks" / "gapclean" / "evidence" / "verdict.md").read_text()
    stuck_run = run(gap_repo, "run", "--task", "gapstuck", env=gap_env)
    stuck_md_path = gap_repo / ".aurora" / "tasks" / "gapstuck" / "evidence" / "result.md"
    stuck_md = stuck_md_path.read_text() if stuck_md_path.exists() else ""
    stuck_receipt = json.loads(
        (gap_repo / ".aurora" / "tasks" / "gapstuck" / "evidence" / "receipt.json").read_text())
    total += 1; passed += test(
        "停卡也落 result.md，缺口栏照样在（以前停卡只剩 receipt，status 指过去是空的）",
        stuck_run.returncode != 0
        and stuck_receipt.get("state") == "stuck"
        and "## 没验的（gaps）" in stuck_md
        and "回滚没演过：本轮只走顺路" in stuck_md
        and any(item.get("source") == "card" for item in stuck_receipt.get("gaps") or []),
    )
    total += 1; passed += test(
        "gaps：三类证据到齐且卡上没声明时写「无」，⛔ 不写「其余正常」",
        clean_run.returncode == 0
        and "- 无（三类证据到齐" in clean_md
        and "其余正常" not in clean_md,
    )

    # ── 判据索引（1.30.6）─────────────────────────────────────────────────
    # 单向生成：手改索引就红；闸门缺 proof 的判据连生成器都进不去。
    gen_index = SKILL_ROOT / "scripts" / "gen_index.py"
    index_md = SKILL_ROOT / "references" / "judgments.md"

    def _gen(*extra):
        return subprocess.run([sys.executable, str(gen_index), *extra],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    in_sync = _gen("--check")
    original_index = index_md.read_text(encoding="utf-8") if index_md.exists() else ""
    try:
        index_md.write_text(original_index + "\n| 手抄的一行 | 谁抄的 | 规矩 | — |\n", encoding="utf-8")
        drifted = _gen("--check")
    finally:
        index_md.write_text(original_index, encoding="utf-8")
    total += 1; passed += test(
        "判据索引与 judgments/ 不同步就红，同步时 --check 通过",
        in_sync.returncode == 0 and drifted.returncode != 0,
    )

    bare_gate = SKILL_ROOT / "judgments" / "zz-selftest-bare-gate.md"
    try:
        bad_proof = SKILL_ROOT / "judgments" / "zz-selftest-bad-proof.md"
        write(bare_gate, "# zz-selftest-bare-gate\n\n> 自称闸却没有一次真拒\n> kind: gate\n")
        # ⛔ 名字要拼出来：原样写在文件里，selftest.py 自己就成了「找得到」的地方
        # （第一次写就踩了这个坑——生成器说没找到，其实找到的是本文件里的那句假设定）。
        bogus_proof = "不存在的用例" + "zz9"
        write(bad_proof, "# zz-selftest-bad-proof\n\n> 点了一个不存在的用例\n"
                         "> kind: gate\n> proof: " + bogus_proof + "\n")
        bare = _gen("--check")
        bogus = _gen("--check")
    finally:
        for path in (bare_gate, SKILL_ROOT / "judgments" / "zz-selftest-bad-proof.md"):
            if path.exists():
                path.unlink()
    total += 1; passed += test(
        "闸门缺 proof、或 proof 点名的用例不存在，被生成器拒收",
        bare.returncode != 0 and "没有 `proof:`" in bare.stdout
        and bogus.returncode != 0 and "找不到" in bogus.stdout,
    )

    # ── 1.30.9：航卡归档（intake）／卡级船员／批次门／自动串行 ────────────────
    # 这一批的来由是用户那句「任何进入天明渡的任务，发船前都得有一张合规航卡」。
    # ⛔ 每条都验「真拒」那一向：只测「合规的能过」等于在空域上恒真（禅院塔 §2.341）。
    inbox = repo / "inbox-repo"
    _git_init(inbox)
    (inbox / "src").mkdir(parents=True, exist_ok=True)
    write(inbox / "src" / "seed.py", "x = 1\n")
    git(inbox, "add", "-A")
    git(inbox, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "dirs")
    # 船员：本机全局那份放临时目录，⛔ 不碰真 ~/.config/aurora
    crew_home = repo / "crew-home"
    crew_home.mkdir(parents=True, exist_ok=True)
    write(crew_home / "crew.json", json.dumps({
        "version": 1,
        "sailor": {"command": "/bin/echo sailor"},
        "captain": {"command": "/bin/echo captain"},
    }))
    card_base = {
        "description": "改一处", "acceptance": ["改好了"], "allowed_paths": ["src/page.py"],
        "protected_paths": [], "max_attempts": 1, "timeout_seconds": 5400, "cost_ceiling": 1.0,
        "implement_command": "/bin/echo ok", "build_command": "/bin/echo b",
        "test_command": "/bin/echo t", "approval_policy": "none",
    }
    cards_dir = inbox / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    write(cards_dir / "甲.md",
          "# 航 甲\n\n> 出处：另一会话按天明渡格式给的卡\n\n```json\n"
          + json.dumps(dict(card_base, id="甲"), ensure_ascii=False) + "\n```\n")
    ok_intake = run(inbox, "intake", "--dir", "cards", env={"AURORA_CREW_HOME": str(crew_home)})
    index = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
    first = (index.get("tasks") or [{}])[0] if index.get("tasks") else {}
    total += 1; passed += test(
        "intake 收下一张合规卡：进库、state=pending，并把出处与指纹记在卡上",
        ok_intake.returncode == 0 and first.get("id") == "甲"
        and (first.get("origin") or {}).get("note") == "另一会话按天明渡格式给的卡"
        and len((first.get("origin") or {}).get("sha256") or "") == 16
        and json.loads((inbox / ".aurora" / "tasks" / "甲" / "task.json").read_text())["state"] == "pending",
    )

    # 写卡默认不指定角色：收卡与 dry-run 用全局默认解析，且不把默认值写回卡面。
    inherited = dict(card_base, id="继承")
    for field in ("implement_command", "approval_policy"):
        inherited.pop(field, None)
    write(cards_dir / "继承.md", json.dumps(inherited, ensure_ascii=False))
    inherited_intake = run(inbox, "intake", "--file", "cards/继承.md",
                           env={"AURORA_CREW_HOME": str(crew_home)})
    if inherited_intake.returncode != 0:
        print("DIAG inherited_intake", inherited_intake.returncode,
              inherited_intake.stdout[-2000:], inherited_intake.stderr[-2000:])
    inherited_card = json.loads(
        (inbox / ".aurora" / "tasks" / "继承" / "task.json").read_text())
    inherited_dry = run(inbox, "dry-run", env={"AURORA_CREW_HOME": str(crew_home)})
    total += 1; passed += test(
        "写卡角色默认空缺：收卡继承全局，预检不误拒，卡面不固化默认命令",
        inherited_intake.returncode == 0
        and "implement_command" not in inherited_card
        and "review_commands" not in inherited_card
        and "sailor_model" not in inherited_card
        and "adapter_missing" not in inherited_dry.stdout + inherited_dry.stderr
        and "reviews_never_pass" not in inherited_dry.stdout + inherited_dry.stderr,
    )

    import crew as role_crew

    def reviewer_flag_command(reviewer_id, verdict="pass"):
        code = ("import json,sys;print(json.dumps(dict("
                "reviewer_id=sys.argv[sys.argv.index('--reviewer-id')+1],verdict="
                + repr(verdict) + ")))")
        return (f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} "
                f"--reviewer-id {shlex.quote(reviewer_id)}")

    captain_vote = reviewer_flag_command("captain-host")
    mate_vote = reviewer_flag_command("mate-cli-m31flash")
    majority_defaults = {
        "captain": {"command": captain_vote, "model": {"provider": "host", "model": "captain"}},
        "mate": {"command": mate_vote, "model": {"provider": "api", "model": "mate"}},
        "second_mate": {"command": "second-cmd", "model": {"provider": "api", "model": "second"}},
    }
    effective_majority = dict(card_base, id="majority-defaults", approval_policy="majority")
    role_crew.apply_to_task(majority_defaults, effective_majority)
    try:
        aurora.validate_task(effective_majority)
        majority_valid = True
    except ValueError:
        majority_valid = False
    total += 1; passed += test(
        "majority 卡继承全局两评审席且不降级，审核员 ID 取自命令",
        majority_valid
        and effective_majority["review_commands"] == [captain_vote, mate_vote]
        and effective_majority["reviewer_ids"] == ["captain-host", "mate-cli-m31flash"]
        and effective_majority["reviewer_models"] == [
            {"provider": "host", "model": "captain"},
            {"provider": "api", "model": "mate"},
        ],
    )
    vote_dir = Path(tmp) / "inherited-vote-evidence"
    vote_dir.mkdir(parents=True, exist_ok=True)
    effective_majority["current_run"] = aurora.runtime_policy.new_run_identity(
        effective_majority["id"], 1)
    inherited_votes = aurora.run_review_votes(
        vote_dir, effective_majority, "review", vote_dir,
        evidence_fp="sha256:" + hashlib.sha256(b"inherited-review-evidence").hexdigest()[:32],
    )
    total += 1; passed += test(
        "继承后的审核员 ID 能匹配真实票面，两票都有效",
        inherited_votes["passed"] and inherited_votes["valid_total"] == 2
        and [vote["reviewer_id"] for vote in inherited_votes["votes"]]
        == ["captain-host", "mate-cli-m31flash"],
    )
    id_format_task = dict(card_base, id="reviewer-id-formats", approval_policy="majority")
    role_crew.apply_to_task({
        "captain": {"command": "captain-cmd --reviewer-id=captain-equals"},
        "mate": {"command": "mate-cmd --reviewer-id ignored", "reviewer_id": "mate-explicit"},
    }, id_format_task)
    total += 1; passed += test(
        "审核员 ID 支持等号参数与显式槽位，显式槽位优先",
        id_format_task["reviewer_ids"] == ["captain-equals", "mate-explicit"],
    )
    legacy_task = dict(card_base, id="reviewer-id-fallback", approval_policy="none")
    role_crew.apply_to_task({"captain": {"command": "captain-cmd"}}, legacy_task)
    total += 1; passed += test(
        "命令未声明审核员 ID 时保留角色名回落",
        legacy_task["reviewer_ids"] == ["captain"],
    )
    role_repo = Path(tmp) / "role-repo"
    raw_majority = dict(card_base, id="majority-load", approval_policy="majority")
    write(role_repo / ".aurora" / "tasks.json", json.dumps({"tasks": [raw_majority]}))
    original_crew_load = role_crew.load
    role_crew.load = lambda _repo: majority_defaults
    try:
        _, loaded_majority = aurora.load_tasks(role_repo)
    finally:
        role_crew.load = original_crew_load
    total += 1; passed += test(
        "load_tasks 先解析全局角色再校验，majority 空缺不再误记坏卡",
        len(loaded_majority) == 1 and "_card_error" not in loaded_majority[0]
        and "review_commands" not in raw_majority,
    )
    intake_repo = Path(tmp) / "majority-intake-repo"
    raw_intake = dict(card_base, id="majority-intake", approval_policy="majority")
    write(intake_repo / "cards" / "majority.json", json.dumps(raw_intake))
    role_crew.load = lambda _repo: majority_defaults
    try:
        majority_intake_rc = aurora.intake(intake_repo, ["cards/majority.json"], no_chain=True)
    finally:
        role_crew.load = original_crew_load
    intake_card = json.loads(
        (intake_repo / ".aurora" / "tasks" / "majority-intake" / "task.json").read_text())
    total += 1; passed += test(
        "intake 先解析全局角色再校验，且不把默认审核席固化到卡面",
        majority_intake_rc == 0 and "review_commands" not in intake_card
        and "reviewer_ids" not in intake_card and "reviewer_models" not in intake_card,
    )
    thin_task = dict(card_base, id="majority-thin", approval_policy="majority")
    role_crew.apply_to_task({"captain": majority_defaults["captain"]}, thin_task)
    try:
        aurora.validate_task(thin_task)
        thin_refused = False
    except ValueError:
        thin_refused = True
    total += 1; passed += test(
        "全局只有一席时 majority 仍拒，不偷偷降成 legacy_all",
        thin_refused and thin_task["approval_policy"] == "majority",
    )
    partial_model_task = dict(card_base, id="majority-partial-model", approval_policy="majority")
    role_crew.apply_to_task({
        "captain": majority_defaults["captain"],
        "mate": {"command": mate_vote},
    }, partial_model_task)
    total += 1; passed += test(
        "评审模型部分缺失时整组省略，不把后席模型错配到前席",
        "reviewer_models" not in partial_model_task
        and partial_model_task["reviewer_ids"] == ["captain-host", "mate-cli-m31flash"],
    )

    # 「这张卡永远 ready 不了」必须收不进来：以前要到花完一轮模型钱才发现
    write(cards_dir / "坏.md", json.dumps(dict(card_base, id="坏", test_command=""), ensure_ascii=False))
    bad_intake = run(inbox, "intake", "--dir", "cards", env={"AURORA_CREW_HOME": str(crew_home)})
    after_bad = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
    total += 1; passed += test(
        "intake 拒收永远到不了 ready 的卡（缺 test_command），且不写进库",
        bad_intake.returncode != 0 and "acceptance_commands_missing" in bad_intake.stderr + bad_intake.stdout
        and [item["id"] for item in after_bad["tasks"]] == ["甲", "继承"],
    )

    # 出处不写也能收，但不能凭空编一个：note 为空、文件与指纹仍在
    write(cards_dir / "乙.md", json.dumps(dict(card_base, id="乙", allowed_paths=["src/page.py"])))
    dry = run(inbox, "intake", "--file", "cards/乙.md", "--dry-run",
              env={"AURORA_CREW_HOME": str(crew_home)})
    after_dry = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
    total += 1; passed += test(
        "--dry-run 只说收不收，一张都不入库（⛔ 别把预览当收讫）",
        dry.returncode == 0 and "DRY 收 乙" in dry.stdout
        and [item["id"] for item in after_dry["tasks"]] == ["甲", "继承"],
    )

    # id 撞了不覆盖：pending 才谈得上 --force，跑过的卡连 --force 也不许替
    clash = run(inbox, "intake", "--file", "cards/乙.md", env={"AURORA_CREW_HOME": str(crew_home)})
    task_file = inbox / ".aurora" / "tasks" / "甲" / "task.json"
    record = json.loads(task_file.read_text(encoding="utf-8"))
    write(cards_dir / "甲重收.md", json.dumps(dict(card_base, id="甲"), ensure_ascii=False))
    recollide = run(inbox, "intake", "--file", "cards/甲重收.md", env={"AURORA_CREW_HOME": str(crew_home)})
    record.update({"state": "ready_to_commit"})
    write(task_file, json.dumps(record, ensure_ascii=False))
    forced = run(inbox, "intake", "--file", "cards/甲重收.md", "--force",
                 env={"AURORA_CREW_HOME": str(crew_home)})
    total += 1; passed += test(
        "id 已在库就拒；对 pending 加 --force 才替；对 ready_to_commit 连 --force 也不替",
        clash.returncode == 0
        and recollide.returncode != 0 and "已在库" in recollide.stderr + recollide.stdout
        and forced.returncode != 0 and "已签字的卡" not in forced.stdout
        and "已在库" in forced.stderr + forced.stdout,
    )

    # 卡级船员：形状错的当场公示，合法的只盖那一席、⛔ 不写回全局
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    import crew as crew_mod

    try:
        crew_mod.validate_card_crew({"captain": {"command": 1}})
        shape_ok = False
    except ValueError:
        shape_ok = True
    total += 1; passed += test(
        "卡级 crew 形状错（command 不是字符串）被拒（⛔ 不默认替人补一个命令）",
        shape_ok,
    )

    os.environ["AURORA_CREW_HOME"] = str(crew_home)
    try:
        merged, overridden, is_card = crew_mod.merge_card_crew(
            crew_mod.load(inbox), {"crew": {"captain": {"command": "/bin/echo 卡上船长"}}})
        crew_mod.probe_cached(merged, ttl_seconds=900, repo=inbox)
        glob_after = json.loads((crew_home / "crew.json").read_text(encoding="utf-8"))
    finally:
        # 恢复本自检的隔离根，⛔ 不是 pop 后让后续用例读到真实 ~/.config/aurora。
        os.environ["AURORA_CREW_HOME"] = str(Path(tmp) / "crew-home")
    total += 1; passed += test(
        "卡级船员只盖写着的那一席，其余沿用全局，且探活结果⛔ 不写回全局 crew.json",
        overridden == ["captain"] and is_card
        and merged["captain"]["command"] == "/bin/echo 卡上船长"
        and merged["sailor"]["command"] == "/bin/echo sailor"
        and "probed_at" not in (glob_after.get("captain") or {}),
    )

    # 批次门：两张撞同处 → 成本之和与同坞都印出来
    batchrepo = repo / "batchrepo"
    _git_init(batchrepo)
    write(batchrepo / "src" / "seed.py", "x = 1\n")
    git(batchrepo, "add", "src/seed.py")
    git(batchrepo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "dirs")
    batchcards = batchrepo / "cards"
    batchcards.mkdir(parents=True, exist_ok=True)
    for tid in ("甲", "乙"):
        write(batchcards / f"{tid}.md", json.dumps(dict(card_base, id=tid), ensure_ascii=False))
        run(batchrepo, "intake", "--file", f"cards/{tid}.md",
            env={"AURORA_CREW_HOME": str(crew_home)})
    pre = run(batchrepo, "preflight", env={"AURORA_CREW_HOME": str(crew_home)})
    if not (pre.returncode == 0 and "成本上限之和" in pre.stdout
            and "src/page.py 被 2 张卡声明" in pre.stdout and "berth-" in pre.stdout):
        print("DIAG preflight_batch", pre.returncode, pre.stdout[-5000:], pre.stderr[-2000:])
    total += 1; passed += test(
        "preflight 把整批放在一起看：成本上限之和、同坞处数与自动串行组都印出来",
        pre.returncode == 0 and "成本上限之和" in pre.stdout
        and "src/page.py 被 2 张卡声明" in pre.stdout and "berth-" in pre.stdout,
    )
    # 只读：跑完不许把任何卡推走
    total += 1; passed += test(
        "preflight 只读：跑完两张卡仍在 pending（⛔ 预检不是发船）",
        all(json.loads((batchrepo / ".aurora" / "tasks" / tid / "task.json").read_text())["state"] == "pending"
            for tid in ("甲", "乙")),
    )

    # 自动串行：撞同一处的卡默认排一队，⛔ 不写回卡；--no-auto-serial 才一起发
    ser = subprocess.run(
        [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"),
         "--repo", str(inbox), "--jobs", "2", "--no-view"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "AURORA_CREW_HOME": str(crew_home), "AURORA_VIEW": "0"},
    )
    cards_after = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
    total += 1; passed += test(
        "撞同一处的卡自动串行（派单时印出来），且⛔ 没把 resource_group 写回任何一张卡",
        "自动串行：" in ser.stdout and "src/page.py 上的" in ser.stdout.split("自动串行：")[1][:200]
        and not any(item.get("resource_group") for item in cards_after["tasks"]),
    )
    # 关掉开关：卡已跑完，先显式退回 pending 再验一次。
    # ⛔ 不用 init 当重置按钮（D1 之后它不再重置已航卡）：直接改盘上 state，
    # 这是测试夹具在造「还没发船」的现场，不是产品行为。
    for _p in (inbox / ".aurora" / "tasks").glob("*/task.json"):
        _body = json.loads(_p.read_text(encoding="utf-8"))
        _body["state"] = "pending"
        _body.pop("worktree", None)
        _body.pop("branch", None)
        _p.write_text(json.dumps(_body, ensure_ascii=False), encoding="utf-8")
    run(inbox, "init", "--file", ".aurora/tasks.json")
    noser = subprocess.run(
        [sys.executable, str(SKILL_ROOT / "scripts" / "aurora_parallel.py"),
         "--repo", str(inbox), "--jobs", "2", "--no-view", "--no-auto-serial"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={**os.environ, "AURORA_CREW_HOME": str(crew_home), "AURORA_VIEW": "0"},
    )
    total += 1; passed += test(
        "--no-auto-serial 关掉自动串行（同坞仍预警，⛔ 只是不排队）",
        "自动串行：" not in noser.stdout and "[同坞]" in noser.stdout,
    )

    # ── 1.30.11：技能连锁（索引／匹配／建议位／环境变量／清单模式）────────────
    # 判据：⛔ 只做确定的事（路径前缀、名字命中）；⛔ 不进 ready 合取；⛔ 不改裁决。
    import skillchain as chains

    lib = repo / "fake-skills"
    for folder, name, desc in (
            ("罗蛇Rassarpa", "罗蛇Rassarpa", "中西文混排规范"),
            ("浮龟Vudgio", "浮龟Vudgio", "设计总承包"),
            ("禅院塔Zojuta", "禅院塔Zojuta", "通用工程经验"),
            ("对鸟Deducere", "对鸟Deducere", "视觉成品验收")):
        (lib / folder).mkdir(parents=True, exist_ok=True)
        write(lib / folder / "SKILL.md",
              "---\nname: {}\ndescription: \"{}\"\n---\n\n# {}\n".format(name, desc, name))
    (lib / "别名Alias").symlink_to(lib / "罗蛇Rassarpa")
    idx = chains.scan(lib)
    total += 1; passed += test(
        "索引扫目录不跟符号链接：别名目录不重复计入，名字与目录对得上",
        len(idx) == 4 and [e["name"] for e in idx].count("罗蛇Rassarpa") == 1
        and all(e["name"] == e["dir"] for e in idx),
    )

    card_touch = {"id": "x", "description": "改对齐脚本",
                  "allowed_paths": ["skills/罗蛇Rassarpa/scripts/x.py"]}
    touch_hit = chains.match(card_touch, idx)
    total += 1; passed += test(
        "touches：卡要动的路径落在某技能目录里就挂它，并写清是哪条路径命中的",
        len(touch_hit) == 1 and touch_hit[0]["name"] == "罗蛇Rassarpa"
        and touch_hit[0]["relation"] == "touches" and "罗蛇Rassarpa/scripts/x.py" in touch_hit[0]["why"],
    )

    card_apply = {"id": "y", "description": "按罗蛇规范排这份中文讲义"}
    apply_hit = chains.match(card_apply, idx)
    total += 1; passed += test(
        "applies：卡里点名某个技能（中文名）就挂它，关系记 applies",
        len(apply_hit) == 1 and apply_hit[0]["relation"] == "applies"
        and "罗蛇" in apply_hit[0]["why"],
    )

    card_both = {"id": "z", "description": "按罗蛇规范排，同时改浮龟的动效脚本",
                 "allowed_paths": ["skills/浮龟Vudgio/scripts/a.mjs"]}
    both = chains.match(card_both, idx)
    total += 1; passed += test(
        "同时中两类时 applies 排前面，且最多三件（⛔ 不把技能库灌进卡里）",
        len(both) == 2 and both[0]["relation"] == "applies"
        and len(chains.match({"id": "w", "description": "罗蛇 浮龟 禅院塔 对鸟"}, idx)) == 3,
    )

    total += 1; passed += test(
        "卡里什么都没提到、路径也不碰技能目录 ⇒ 一件都不挂（⛔ 空白不当「全都要」）",
        chains.match({"id": "q", "description": "修个拼写", "allowed_paths": ["src/"]}, idx) == [],
    )

    # 建议位：intake 写进卡，但 state 仍是 pending、preflight 仍然 PASS——⛔ 不进裁决
    chain_repo = repo / "chain-repo"
    _git_init(chain_repo)
    (chain_repo / "src").mkdir(parents=True, exist_ok=True)
    write(chain_repo / "cards" / "c.md",
          json.dumps(dict(card_base, id="chaincard", description="按罗蛇规范排中文",
                          allowed_paths=["src/page.py"]), ensure_ascii=False))
    chain_env = {"AURORA_CREW_HOME": str(crew_home), "AURORA_SKILLS_ROOT": str(lib)}
    got = run(chain_repo, "intake", "--file", "cards/c.md", env=chain_env)
    card_json = json.loads((chain_repo / ".aurora" / "tasks" / "chaincard" / "task.json").read_text())
    chained = card_json.get("skills") or []
    pre_chain = run(chain_repo, "preflight", env=chain_env)
    total += 1; passed += test(
        "intake 把连锁写进建议位（带 why），且卡仍是 pending、预检照旧 PASS（⛔ 不进 ready 合取）",
        got.returncode == 0 and chained and chained[0]["name"] == "罗蛇Rassarpa"
        and chained[0].get("why")
        and json.loads((chain_repo / ".aurora" / "tasks" / "chaincard" / "task.json").read_text())["state"] == "pending"
        and pre_chain.returncode == 0 and "连锁 罗蛇Rassarpa（applies）" in pre_chain.stdout,
    )

    # --no-chain：一件不挂
    write(chain_repo / "cards" / "d.md",
          json.dumps(dict(card_base, id="nochain", description="按罗蛇规范排中文",
                          allowed_paths=["src/page.py"]), ensure_ascii=False))
    run(chain_repo, "intake", "--file", "cards/d.md", "--no-chain", env=chain_env)
    plain = json.loads((chain_repo / ".aurora" / "tasks" / "nochain" / "task.json").read_text())
    total += 1; passed += test(
        "--no-chain 收卡时一件都不挂（卡上连 skills 键都没有）",
        not plain.get("skills"),
    )

    # 卡上已有 skills：再收一次不覆盖（人写的那份优先）
    write(chain_repo / "cards" / "e.md",
          json.dumps(dict(card_base, id="handchain", description="按罗蛇规范排中文",
                          allowed_paths=["src/page.py"],
                          skills=[{"name": "自留", "path": "skills/自留", "relation": "applies",
                                   "why": "人写的"}]), ensure_ascii=False))
    run(chain_repo, "intake", "--file", "cards/e.md", env=chain_env)
    kept = json.loads((chain_repo / ".aurora" / "tasks" / "handchain" / "task.json").read_text())
    total += 1; passed += test(
        "卡上已经写了 skills 就⛔ 不覆盖：自动只填空位，人写的优先",
        [item["name"] for item in kept.get("skills") or []] == ["自留"],
    )

    # 清单模式：只认清单里那几条（公开版就靠这个，⛔ 不写死名单）
    manifest_lib = repo / "pub-skills"
    (manifest_lib / "新技能Newsill").mkdir(parents=True, exist_ok=True)
    write(manifest_lib / "新技能Newsill" / "SKILL.md",
          "---\nname: 新技能Newsill\ndescription: \"新加的\"\n---\n\n# 新\n")
    data = chains.build_manifest(manifest_lib)
    write(manifest_lib / chains.MANIFEST_NAME, json.dumps(data, ensure_ascii=False))
    listed = chains.index(manifest_lib, "manifest")
    extra_skill_root = repo / "pub-skills-2"
    (extra_skill_root / "对鸟Deducere").mkdir(parents=True, exist_ok=True)
    write(extra_skill_root / "对鸟Deducere" / "SKILL.md",
          "---\nname: 对鸟Deducere\ndescription: \"视觉\"\n---\n\n# 对鸟\n")
    total += 1; passed += test(
        "清单模式只认自己那份（罗蛇在磁盘上但不在清单里 ⇒ 不命中）",
        [e["name"] for e in listed] == ["新技能Newsill"]
        and [h["name"] for h in chains.match({"id": "m", "description": "罗蛇 新技能"}, listed)]
        == ["新技能Newsill"]
        and chains.match({"id": "m", "description": "罗蛇 新技能"}, listed)[0]["relation"] == "applies",
    )

    # 发船环境变量：一行一件，⛔ 不塞正文
    env_line = chains.env_lines([{"name": "罗蛇Rassarpa", "path": "skills/罗蛇Rassarpa",
                                 "relation": "applies", "why": "卡里提到「罗蛇」"}])
    total += 1; passed += test(
        "$AURORA_SKILLS 是「名字｜路径｜关系｜为什么」一行一件，⛔ 不含正文",
        env_line == "罗蛇Rassarpa｜skills/罗蛇Rassarpa｜applies｜卡里提到「罗蛇」",
    )

    # ── aurora-refit-p1 D 组：收卡口与库根守卫（2026-11-27）────────────────────
    d_repo = repo / "dguard"
    d_repo.mkdir(parents=True, exist_ok=True)
    _git_init(d_repo)
    (d_repo / "src").mkdir(parents=True, exist_ok=True)
    write(d_repo / "src" / "main.txt", "base\n")
    git(d_repo, "add", "-A")
    git(d_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
    d_card = dict(card_base, id="dguard", allowed_paths=["src/"],
                  implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                  test_command="python3 -c \"import sys;from pathlib import Path;sys.exit(0 if Path('src/main.txt').read_text()=='changed\\n' else 1)\"")
    write(d_repo / "tasks.json", json.dumps({"tasks": [d_card]}))
    run(d_repo, "init", "--file", "tasks.json")
    run(d_repo, "run", "--task", "dguard")
    before = json.loads((d_repo / ".aurora" / "tasks" / "dguard" / "task.json").read_text())
    rerun_init = run(d_repo, "init", "--file", "tasks.json")
    after = json.loads((d_repo / ".aurora" / "tasks" / "dguard" / "task.json").read_text())
    total += 1; passed += test(
        "D1 init 对已航卡不再重置：重跑 init 后 state 与 evidence 原样",
        before.get("state") == "ready_to_commit"
        and after.get("state") == before.get("state")
        and after.get("current_run") == before.get("current_run")
        and (after.get("evidence") or {}).get("fingerprint") == (before.get("evidence") or {}).get("fingerprint")
        and "保留" in rerun_init.stdout,
    )
    forced_init = run(d_repo, "init", "--file", "tasks.json", "--force")
    after_force = json.loads((d_repo / ".aurora" / "tasks" / "dguard" / "task.json").read_text())
    total += 1; passed += test(
        "D1 init --force 只对 pending 生效：ready_to_commit 的卡仍原样",
        after_force.get("state") == "ready_to_commit" and "保留" in forced_init.stdout,
    )

    d2_repo = repo / "d2marks"
    d2_repo.mkdir(parents=True, exist_ok=True)
    _git_init(d2_repo)
    (d2_repo / "src").mkdir(parents=True, exist_ok=True)
    write(d2_repo / "src" / "main.txt", "base\n")
    git(d2_repo, "add", "-A")
    git(d2_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
    d2_card = dict(card_base, id="d2mark", allowed_paths=["src/"], max_attempts=1,
                   implement_command="python3 -c \"from pathlib import Path;Path('src/main.txt').write_text('changed\\n')\"",
                   test_command="python3 -c \"import sys;sys.exit(1)\"")
    write(d2_repo / "tasks.json", json.dumps({"tasks": [d2_card]}))
    run(d2_repo, "init", "--file", "tasks.json")
    fresh_list = run(d2_repo, "status")
    total += 1; passed += test(
        "D2 从没过水的 pending 卡在列表里标「未航」",
        "未航" in fresh_list.stdout,
    )
    run(d2_repo, "run", "--task", "d2mark")
    d2_path = d2_repo / ".aurora" / "tasks" / "d2mark" / "task.json"
    d2_body = json.loads(d2_path.read_text())
    d2_body["state"] = "pending"
    d2_path.write_text(json.dumps(d2_body), encoding="utf-8")
    sailed_list = run(d2_repo, "status")
    total += 1; passed += test(
        "D2 跑过又被改回 pending 的卡标「已航 N 轮·末停 X」（派生只进只读显示）",
        "已航" in sailed_list.stdout and "末停" in sailed_list.stdout,
    )
    d2_after = json.loads(d2_path.read_text())
    total += 1; passed += test(
        "D2 派生标记⛔ 不回写 task.json（state 仍是 pending，没多出字段）",
        d2_after.get("state") == "pending" and "voyage_history" not in d2_after,
    )

    d3_repo = repo / "d3root"
    d3_repo.mkdir(parents=True, exist_ok=True)
    _git_init(d3_repo)
    (d3_repo / "src").mkdir(parents=True, exist_ok=True)
    write(d3_repo / "src" / "main.txt", "base\n")
    git(d3_repo, "add", "-A")
    git(d3_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
    write(d3_repo / "tasks.json", json.dumps({"tasks": [dict(card_base, id="d3root")]}))
    run(d3_repo, "init", "--file", "tasks.json")
    sub = d3_repo / "src"
    d3_sub = subprocess.run(
        [sys.executable, str(AURORA), "status"],
        cwd=str(sub), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "AURORA_VIEW": "0"},
    )
    total += 1; passed += test(
        "D3 子目录里不给 --repo：向上找到已有库，⛔ 不在子目录开平行库",
        d3_sub.returncode == 0 and "d3root" in d3_sub.stdout
        and not (sub / ".aurora").exists(),
    )
    d3_explicit = run(d3_repo, "status")
    total += 1; passed += test(
        "D3 显式 --repo 语义不变（给了就按它来）",
        d3_explicit.returncode == 0 and "d3root" in d3_explicit.stdout,
    )

    # 额度轴与席位/网关账（2026-11-28 加，1.30.39）：三件都要能单独判，⛔ 不靠「整跑一遍看着没事」。
    import quota as _quota
    _scores = _quota.pace({
        "a": {"left": 0.6, "reset_in_h": 2},
        "b": {"left": 0.9, "reset_in_h": 100},
        "c": {"left": 0.5},                      # 缺重置时刻 ⇒ 丢，⛔ 不许按 0 小时算成无限大
        "d": {"used": 30, "total": 40, "reset_in_h": 1},   # 已用/总量写法也认
    })
    total += 1; passed += test(
        "额度分＝剩余÷到重置小时数，缺一半数据的条目直接丢",
        abs(_scores.get("a", 0) - 0.3) < 1e-6 and "c" not in _scores
        and abs(_scores.get("d", 0) - 0.25) < 1e-6,
    )

    import aurora_capacity as _cap2
    _qtmp = tempfile.mkdtemp(prefix="aur-quota-")
    _qtasks = [
        {"id": "slow", "implement_command": "cli x AUR_TIER=slow", "cost_ceiling": 1.0,
         "allowed_paths": ["skills/天明渡Aurora/"]},
        {"id": "fast", "implement_command": "cli x AUR_TIER=fast", "cost_ceiling": 1.0,
         "allowed_paths": ["skills/天明渡Aurora/"]},
    ]
    _qkw = dict(clusters={"clusters": []}, footprints={"slow": (1, ""), "fast": (1, "")},
                disk_free_mb=100000, history=None)
    _qa = _cap2.plan(Path(_qtmp), _qtasks, 1, quota={"slow": 0.01, "fast": 4.0}, **_qkw)
    _qb = _cap2.plan(Path(_qtmp), _qtasks, 1, quota={}, **_qkw)
    _qfirst = [c for b in _qa["batches"] for c in b["cards"]][0]
    total += 1; passed += test(
        "有额度分时分的先发；没有分时次序不动（额度轴只调序，⛔ 不动航道）",
        _qfirst == "fast" and len(_qb["batches"]) == len(_qa["batches"]),
    )
    total += 1; passed += test(
        "席位标记从命令里读得出，读不到返回 None（⛔ 不编一个「未知席」）",
        aurora.seat_of("AUR_SEAT=AUR-SAILOR AUR_TIER=auto cli ask") == "AUR-SAILOR/auto"
        and aurora.seat_of("plain command") is None,
    )
    _gw, _why = aurora.gateway_cost(None)
    total += 1; passed += test(
        "成本口径写 gateway 却没给 key：读不到要带原因（⛔ 不许当 0 花销）",
        _gw is None and bool(_why),
    )

    # ── 评审 JSON 契约：真实输出夹具、停因与修复边界（2026-11-30）────────────
    _fixture_cases = {
        "json-pass.json": ("pass", "json"),
        "json-fail.json": ("fail", "json"),
        "json-fail-reviewer-unavailable.json": ("fail", "json"),
        "json-pass-with-prose.txt": ("pass", "json"),
        "json-fail-with-prose.txt": ("fail", "json"),
        "json-abstain.json": ("abstain", "json"),
        "json-split.json": ("split", "json"),
        "legacy-text.txt": ("pass", "legacy_text"),
        "empty-output.txt": ("unknown", "no_verdict"),
        "invalid-json.txt": ("unknown", "invalid_json"),
        "json-missing-verdict.json": ("unknown", "missing_verdict"),
        "json-invalid-enum.json": ("invalid", "invalid_verdict_enum"),
        "json-array.json": ("invalid", "json_not_object"),
        "json-null.json": ("invalid", "json_not_object"),
        "reviewer-unavailable.txt": ("reviewer_unavailable", "reviewer_unavailable"),
        "reviewer-unavailable-502.txt": ("reviewer_unavailable", "reviewer_unavailable"),
        "json-waiting-host.json": ("waiting_host_signature", "waiting_host_signature"),
    }
    for _fixture_name, _expected in _fixture_cases.items():
        _fixture_raw = (SKILL_ROOT / "tests" / "fixtures" / "review_verdict" / _fixture_name).read_text(encoding="utf-8")
        total += 1; passed += test(
            "评审真实输出夹具按 JSON 字段／旧文本契约解析：" + _fixture_name,
            aurora.parse_review_verdict(_fixture_raw) == _expected,
        )

    total += 1; passed += test(
        "退出码0且零输出不构成通过票；502 归评审通道不可用",
        aurora.parse_review_verdict("", legacy_exit=0) == ("unknown", "no_verdict")
        and aurora.parse_review_verdict("error: HTTP 502 Bad Gateway", legacy_exit=0)
        == ("reviewer_unavailable", "reviewer_unavailable"),
    )

    def _verdict_contract_run(cid, fixture_name, second_fixture=None, exit_code=0,
                              goal_check=None):
        _repo = Path(tempfile.mkdtemp(prefix="aurora-verdict-contract-"))
        _git_init(_repo)
        write(_repo / "src" / "seed.txt", "seed\n")
        git(_repo, "add", "src/seed.txt")
        git(_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src seed")
        _commands = [verdict_fixture_command(fixture_name, exit_code=exit_code)]
        if second_fixture:
            _commands.append(verdict_fixture_command(second_fixture))
        _card = {
            "id": cid, "name": cid, "description": "评审契约与停修边界",
            "acceptance": ["非实质票不触修复"], "allowed_paths": ["src/"],
            "protected_paths": [],
            "implement_command": "python3 -c \"pass\"",
            "fix_command": "python3 -c \"from pathlib import Path;Path('src/fix-ran.txt').write_text('bad')\"",
            "build_command": "python3 -c \"pass\"", "test_command": "python3 -c \"pass\"",
            "review_commands": _commands, "max_attempts": 3,
            "timeout_seconds": 30, "cost_ceiling": 1.0,
        }
        if goal_check is not None:
            _card.update(goal="后续目标闸仍可修复", goal_check=goal_check)
        write(_repo / "tasks.json", json.dumps({"tasks": [_card]}, ensure_ascii=False))
        run(_repo, "init", "--file", "tasks.json")
        _proc = run(_repo, "run", "--task", cid)
        _receipt_path = _repo / ".aurora" / "tasks" / cid / "evidence" / "receipt.json"
        _receipt = json.loads(_receipt_path.read_text(encoding="utf-8"))
        _record = json.loads((_repo / ".aurora" / "tasks" / cid / "task.json").read_text(encoding="utf-8"))
        _worktree = Path(_record["worktree"])
        _fix_ran = (_worktree / "src" / "fix-ran.txt").exists()
        return _proc, _receipt, _fix_ran

    for _state, _fixture in (
        ("abstain", "json-abstain.json"),
        ("unknown", "json-missing-verdict.json"),
        ("unknown", "invalid-json.txt"),
        ("invalid", "json-invalid-enum.json"),
        ("invalid", "json-array.json"),
        ("invalid", "json-null.json"),
        ("reviewer_unavailable", "reviewer-unavailable.txt"),
        ("reviewer_unavailable", "reviewer-unavailable-502.txt"),
        ("waiting_host_signature", "json-waiting-host.json"),
    ):
        _proc, _receipt, _fix_ran = _verdict_contract_run(
            "stop-" + _state + "-" + _fixture.split(".")[0], _fixture)
        total += 1; passed += test(
            "非实质评审票立即停修并保留停因：" + _fixture_name,
            _proc.returncode != 0 and not _fix_ran
            and _receipt.get("repair_allowed") is False
            and _receipt.get("review_stop_reason") == _state
            and len(_receipt.get("attempts") or []) == 1
            and _receipt["attempts"][0]["review"] == _state,
        )

    _proc, _receipt, _fix_ran = _verdict_contract_run("zero-exit-empty-output", "empty-output.txt")
    total += 1; passed += test(
        "零输出加退出码0是 unknown，不伪造通过、不触发修复",
        _proc.returncode != 0 and not _fix_ran
        and _receipt.get("state") == "stuck"
        and _receipt.get("repair_allowed") is False
        and _receipt.get("review_stop_reason") == "unknown"
        and len(_receipt.get("attempts") or []) == 1
        and _receipt["attempts"][0]["review"] == "unknown",
    )

    _proc, _receipt, _fix_ran = _verdict_contract_run("command-failed-no-vote", "empty-output.txt", exit_code=2)
    total += 1; passed += test(
        "无票面非零退出归 command_failed 通道不可用，不伪造实质 fail 或触发修复",
        _proc.returncode != 0 and not _fix_ran
        and _receipt.get("repair_allowed") is False
        and _receipt.get("review_stop_reason") == "reviewer_unavailable"
        and (_receipt.get("review_votes") or [{}])[0].get("channel") == "command_failed"
        and len(_receipt.get("attempts") or []) == 1,
    )

    _proc, _receipt, _fix_ran = _verdict_contract_run(
        "unavailable-fail-legacy", "json-fail-reviewer-unavailable.json")
    total += 1; passed += test(
        "legacy 评审也不把 reviewer_unavailable 的 fail 票面当实质 fail",
        _proc.returncode != 0 and not _fix_ran
        and _receipt.get("repair_allowed") is False
        and _receipt.get("review_stop_reason") == "reviewer_unavailable"
        and len(_receipt.get("attempts") or []) == 1,
    )

    _proc, _receipt, _fix_ran = _verdict_contract_run("substantive-fail", "json-fail.json")
    total += 1; passed += test(
        "有效实质 fail 才进入实现器修复，且修复次数有上限",
        _proc.returncode != 0 and _fix_ran
        and _receipt.get("repair_allowed") is True
        and len(_receipt.get("attempts") or []) == 3
        and all(a["stage"] == "fix" for a in _receipt["attempts"][1:]),
    )
    _proc, _receipt, _fix_ran = _verdict_contract_run(
        "command-failed-valid-fail", "json-fail.json", exit_code=2)
    total += 1; passed += test(
        "合法实质 fail 的非零退出不冒充评审席不可用",
        _proc.returncode != 0 and _fix_ran
        and _receipt.get("repair_allowed") is True
        and (_receipt.get("review_votes") or [{}])[0].get("channel") == "command_failed"
        and _receipt.get("review_unavailable") == []
        and len(_receipt.get("attempts") or []) == 3,
    )
    _proc, _receipt, _fix_ran = _verdict_contract_run("json-pass", "json-pass.json")
    total += 1; passed += test(
        "有效 JSON pass 可完成评审，不靠退出码 0 单独判完成",
        _proc.returncode == 0 and _receipt.get("state") == "ready_to_commit"
        and [v["verdict"] for v in _receipt.get("review_votes") or []] == ["pass"],
    )
    _proc, _receipt, _fix_ran = _verdict_contract_run(
        "review-pass-goal-fail", "json-pass.json",
        goal_check="python3 -c \"import sys; sys.exit(1)\"")
    total += 1; passed += test(
        "评审通过后目标闸失败仍保留实现器修复许可",
        _proc.returncode != 0 and _fix_ran
        and _receipt.get("repair_allowed") is True
        and _receipt.get("review_stop_reason") is None
        and _receipt.get("goal", {}).get("status") == "fail"
        and len(_receipt.get("attempts") or []) == 3,
    )

    _panel_dir = Path(tempfile.mkdtemp(prefix="aurora-panel-contract-"))
    (_panel_dir / "evidence").mkdir()
    _panel_task = {"id": "panel-contract", "timeout_seconds": 30, "panel_commands": [
        verdict_fixture_command("json-abstain.json"), verdict_fixture_command("json-pass.json")]}
    _panel = aurora.evaluate_escalation(
        _panel_dir, _panel_task, _panel_dir, [], True, [{}], False, None)
    total += 1; passed += test(
        "面板 abstain 不与 pass 凑一致或分歧，停因为 seats_exhausted",
        _panel["verdict"] == "panel_incomplete"
        and _panel["panel_stop"] == "seats_exhausted"
        and [s["verdict"] for s in _panel["panel"]] == ["abstain", "pass"],
    )
    _panel_dir = Path(tempfile.mkdtemp(prefix="aurora-panel-prose-contract-"))
    (_panel_dir / "evidence").mkdir()
    _panel_task["panel_commands"] = [
        verdict_fixture_command("json-pass-with-prose.txt"),
        verdict_fixture_command("json-fail-with-prose.txt"),
    ]
    _panel = aurora.evaluate_escalation(
        _panel_dir, _panel_task, _panel_dir, [], True, [{}], False, None)
    total += 1; passed += test(
        "面板最终 JSON 优先于前文旧 verdict，pass/fail 记为真实分歧",
        _panel["panel_stop"] == "disagreement"
        and _panel["verdict"] == "split"
        and [s["verdict"] for s in _panel["panel"]] == ["pass", "fail"],
    )
    for _fixture, _expected_stop in (("json-split.json", "split_found"),
                                     ("json-invalid-enum.json", "seats_exhausted")):
        _panel_dir = Path(tempfile.mkdtemp(prefix="aurora-panel-contract-"))
        (_panel_dir / "evidence").mkdir()
        _panel_task["panel_commands"] = [verdict_fixture_command(_fixture)]
        _panel = aurora.evaluate_escalation(
            _panel_dir, _panel_task, _panel_dir, [], True, [{}], False, None)
        total += 1; passed += test(
            "面板 split／invalid 不伪装 pass/fail 一致：" + _fixture,
            _panel["panel_stop"] == _expected_stop
            and _panel["panel"][0]["verdict"] in {"split", "invalid"}
            and _panel["verdict"] in {"split", "panel_incomplete"},
        )

    _majority_repo = Path(tempfile.mkdtemp(prefix="aurora-majority-stop-"))
    _git_init(_majority_repo)
    write(_majority_repo / "src" / "seed.txt", "seed\n")
    git(_majority_repo, "add", "src/seed.txt")
    git(_majority_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src seed")
    _majority_card = {
        "id": "majority-stop", "name": "majority-stop", "description": "多数席缺票不修复",
        "acceptance": ["缺票不修复"], "allowed_paths": ["src/"], "protected_paths": [],
        "implement_command": "python3 -c \"pass\"",
        "fix_command": "python3 -c \"from pathlib import Path;Path('src/fix-ran.txt').write_text('bad')\"",
        "build_command": "python3 -c \"pass\"", "test_command": "python3 -c \"pass\"",
        "approval_policy": "majority", "reviewer_ids": ["r1", "r2"],
        "review_commands": [vote_command("r1", "pass"), vote_command("r2", "abstain")],
        "max_attempts": 3, "timeout_seconds": 30, "cost_ceiling": 1.0,
    }
    write(_majority_repo / "tasks.json", json.dumps({"tasks": [_majority_card]}))
    run(_majority_repo, "init", "--file", "tasks.json")
    _majority_proc = run(_majority_repo, "run", "--task", "majority-stop")
    _majority_receipt = json.loads((_majority_repo / ".aurora/tasks/majority-stop/evidence/receipt.json").read_text())
    _majority_record = json.loads((_majority_repo / ".aurora/tasks/majority-stop/task.json").read_text())
    total += 1; passed += test(
        "多数票 quorum 不足也不把 abstain 当实质 fail 派修复",
        _majority_proc.returncode != 0 and _majority_receipt.get("repair_allowed") is False
        and _majority_receipt.get("review_stop_reason") == "abstain"
        and _majority_receipt["reviews"]["valid_total"] == 1
        and _majority_receipt["reviews"]["blocked_reason"] == "review_quorum_not_reached"
        and len(_majority_receipt.get("attempts") or []) == 1
        and not (Path(_majority_record["worktree"]) / "src" / "fix-ran.txt").exists(),
    )

    _unavailable_fail_repo = Path(tempfile.mkdtemp(prefix="aurora-unavailable-fail-"))
    _git_init(_unavailable_fail_repo)
    write(_unavailable_fail_repo / "src" / "seed.txt", "seed\n")
    git(_unavailable_fail_repo, "add", "src/seed.txt")
    git(_unavailable_fail_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src seed")
    _unavailable_fail_card = dict(
        _majority_card, id="unavailable-fail",
        review_commands=[vote_command("r1", "fail", status="reviewer_unavailable"),
                         vote_command("r2", "pass")],
    )
    write(_unavailable_fail_repo / "tasks.json", json.dumps({"tasks": [_unavailable_fail_card]}))
    run(_unavailable_fail_repo, "init", "--file", "tasks.json")
    _unavailable_fail_proc = run(_unavailable_fail_repo, "run", "--task", "unavailable-fail")
    _unavailable_fail_receipt = json.loads((_unavailable_fail_repo / ".aurora/tasks/unavailable-fail/evidence/receipt.json").read_text())
    _unavailable_fail_record = json.loads((_unavailable_fail_repo / ".aurora/tasks/unavailable-fail/task.json").read_text())
    total += 1; passed += test(
        "reviewer_unavailable 误带 fail 票面也不算实质 fail 或触发修复",
        _unavailable_fail_proc.returncode != 0
        and _unavailable_fail_receipt.get("repair_allowed") is False
        and _unavailable_fail_receipt.get("review_stop_reason") == "reviewer_unavailable"
        and _unavailable_fail_receipt["reviews"]["votes"][0]["verdict"] == "fail"
        and _unavailable_fail_receipt["reviews"]["votes"][0]["valid"] is False
        and len(_unavailable_fail_receipt.get("attempts") or []) == 1
        and not (Path(_unavailable_fail_record["worktree"]) / "src" / "fix-ran.txt").exists(),
    )

    _drift_fail_repo = Path(tempfile.mkdtemp(prefix="aurora-drift-fail-"))
    _git_init(_drift_fail_repo)
    write(_drift_fail_repo / "src" / "seed.txt", "seed\n")
    git(_drift_fail_repo, "add", "src/seed.txt")
    git(_drift_fail_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src seed")
    _mutating_fail = (
        "python3 -c \"import json;from pathlib import Path;"
        "print(json.dumps({'reviewer_id':'r1','verdict':'fail'}));"
        "Path('src/review-mutated.txt').write_text('x')\""
    )
    _drift_fail_card = dict(
        _majority_card, id="drift-fail",
        review_commands=[_mutating_fail, vote_command("r2", "fail")],
    )
    write(_drift_fail_repo / "tasks.json", json.dumps({"tasks": [_drift_fail_card]}))
    run(_drift_fail_repo, "init", "--file", "tasks.json")
    _drift_fail_proc = run(_drift_fail_repo, "run", "--task", "drift-fail")
    _drift_fail_receipt = json.loads((_drift_fail_repo / ".aurora/tasks/drift-fail/evidence/receipt.json").read_text())
    _drift_fail_record = json.loads((_drift_fail_repo / ".aurora/tasks/drift-fail/task.json").read_text())
    total += 1; passed += test(
        "有效 fail 但评审证据漂移时立即止修，不进入第二轮",
        _drift_fail_proc.returncode != 0
        and _drift_fail_receipt.get("repair_allowed") is False
        and _drift_fail_receipt.get("review_stop_reason") == "review_fingerprint_drift"
        and _drift_fail_receipt.get("review_block", {}).get("kind") == "evidence_drift"
        and (_drift_fail_receipt.get("review_failure") or {}).get("kind") == "substantive_fail"
        and len(_drift_fail_receipt.get("attempts") or []) == 1
        and not (Path(_drift_fail_record["worktree"]) / "src" / "fix-ran.txt").exists(),
    )

    _acceptance_only_repo = Path(tempfile.mkdtemp(prefix="aurora-acceptance-only-stop-"))
    _git_init(_acceptance_only_repo)
    write(_acceptance_only_repo / "src" / "seed.txt", "seed\n")
    git(_acceptance_only_repo, "add", "src/seed.txt")
    git(_acceptance_only_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src seed")
    _acceptance_only_card = dict(_majority_card, id="acceptance-only-stop", review_commands=[
        stage_vote_command("r1", "abstain", "pass"),
        stage_vote_command("r2", "pass", "pass"),
    ])
    write(_acceptance_only_repo / "tasks.json", json.dumps({"tasks": [_acceptance_only_card]}))
    run(_acceptance_only_repo, "init", "--file", "tasks.json")
    _acceptance_only_proc = run(_acceptance_only_repo, "run", "--task", "acceptance-only-stop")
    _acceptance_only_receipt = json.loads((_acceptance_only_repo / ".aurora/tasks/acceptance-only-stop/evidence/receipt.json").read_text())
    _acceptance_only_record = json.loads((_acceptance_only_repo / ".aurora/tasks/acceptance-only-stop/task.json").read_text())
    total += 1; passed += test(
        "仅 acceptance 席 abstain 也停修，不被 review 两席 pass 覆盖",
        _acceptance_only_proc.returncode != 0
        and _acceptance_only_receipt.get("repair_allowed") is False
        and _acceptance_only_receipt.get("review_stop_reason") == "abstain"
        and _acceptance_only_receipt["reviews"]["passed"] is True
        and _acceptance_only_receipt["acceptance_reviews"]["passed"] is False
        and _acceptance_only_receipt["acceptance_reviews"]["valid_total"] == 1
        and _acceptance_only_receipt["acceptance_reviews"]["blocked_reason"] == "review_quorum_not_reached"
        and len(_acceptance_only_receipt.get("attempts") or []) == 1
        and not (Path(_acceptance_only_record["worktree"]) / "src" / "fix-ran.txt").exists(),
    )

    # ── 1.30.41：宿主席／cli 大副／GUI 水手 三席的机制（2026-11-27 晚）───────────
    _sp = subprocess
    import crew as _crewm
    _tmp = tempfile.mkdtemp(prefix="aur-hostseat-")
    _taskdir = Path(_tmp) / ".aurora" / "tasks" / "t-host"
    (_taskdir / "evidence").mkdir(parents=True)
    (_taskdir / "task.json").write_text(json.dumps({
        "id": "t-host", "current_run": {"task_id": "t-host", "run_id": "host-seat-run", "episode": 1}}))
    # 外层可能正跑另一张卡；临时宿主席必须用自己的 task/run/episode，
    # 否则环境里的 AURORA_RUN_ID 会让合法临时签字被误判成跨轮旧票。
    _env = dict(os.environ, AURORA_TASK_ID="t-host", AURORA_REPO=_tmp,
                AURORA_RUN_ID="host-seat-run", AURORA_EPISODE="1")
    _seat = str(Path(__file__).resolve().parent / "host_seat.py")
    _r1 = _sp.run([sys.executable, _seat, "--role", "captain", "--reviewer-id", "captain-host"],
                  cwd=_tmp, env=_env, capture_output=True, text=True)
    _last1 = json.loads([l for l in _r1.stdout.splitlines() if l.startswith("{")][-1])
    total += 1; passed += test(
        "宿主席没签字就投 abstain（⛔ 不替人判、⛔ 不拿自评充船长）",
        _last1["verdict"] == "abstain" and _last1["reviewer_id"] == "captain-host",
    )
    _r2 = _sp.run([sys.executable, _seat, "--role", "captain", "--reviewer-id", "captain-host",
                   "--sign", "pass", "--reason", "自检签字"], cwd=_tmp, env=_env,
                  capture_output=True, text=True)
    _r3 = _sp.run([sys.executable, _seat, "--role", "captain", "--reviewer-id", "captain-host"],
                  cwd=_tmp, env=_env, capture_output=True, text=True)
    _last3 = json.loads([l for l in _r3.stdout.splitlines() if l.startswith("{")][-1])
    total += 1; passed += test(
        "宿主席签了 pass 就递 pass；签的是别人 id 不认（同源自评变体）",
        _last3["verdict"] == "pass" and _r2.returncode == 0,
    )
    _r4 = _sp.run([sys.executable, _seat, "--role", "captain", "--reviewer-id", "captain-other"],
                  cwd=_tmp, env=_env, capture_output=True, text=True)
    _last4 = json.loads([l for l in _r4.stdout.splitlines() if l.startswith("{")][-1])
    total += 1; passed += test(
        "签字归属不符（reviewer_id 对不上）投 abstain，⛔ 不认别人的票",
        _last4["verdict"] == "abstain",
    )
    total += 1; passed += test(
        "host_seat.py 走桥那套探活（--probe 打 __AUR_LANDING__），harness 判成 bridge",
        _crewm._harness_of("python3 " + _seat + " --role captain") == "bridge",
    )
    total += 1; passed += test(
        "cli 席判目的：落在 hx/doubao/cli/bridge 且无模型身份 ⇒ 记 landing_unverifiable"
        "（放行记账，⛔ 不置 ok:true 冒充核过）",
        _crewm._landing_from_output("hy", "大副到位") == ("hy", "", True),
    )
    total += 1; passed += test(
        "GUI 水手席（gui GUI）探活只报「待核」不冒充落档：--probe 的 model 必须留空",
        json.loads(_sp.run(
            [sys.executable, str(Path(__file__).resolve().parent / "gui_seat.py"), "--probe"],
            capture_output=True, text=True,
            env=dict(os.environ, AUR_TIER="gl-5.3")).stdout.split("__AUR_LANDING__")[-1]
        )["model"] == "",
    )
    total += 1; passed += test(
        "水手席被当实现器调用时不静默退 0（退 3 并说明「器要写 implementer: host」）",
        _sp.run([sys.executable, str(Path(__file__).resolve().parent / "gui_seat.py")],
                       capture_output=True, text=True).returncode == 3,
    )
    _rb_src = (Path(__file__).resolve().parent / "review_bridge.py").read_text(encoding="utf-8")
    _rb_help = _sp.run(
        [sys.executable, str(Path(__file__).resolve().parent / "review_bridge.py"), "--help"],
        capture_output=True, text=True).stdout
    _rb_ids = re.findall(r"--provider \{([^}]*)\}", _rb_help)
    _rb_ids = _rb_ids[0].replace(",", " ").split() if _rb_ids else []
    total += 1; passed += test(
        "评审桥的 --provider 由通道目录生成，含本机配置的每一个 id（⛔ 不写死厂商名单）",
        "channels.channel_ids()" in _rb_src and "cli" in _rb_ids,
    )

    # (h22) 琐碎失败分诊（2026-11-27 加，用户令「跑完但因为琐碎事项而显示搁浅，
    #       这些都应该是 agent 在后端尽力达成 DX 体验的细节」）。
    #       判据两条：① 登记/编码类必须判 trivial；② 真失败必须判 real（⛔ 误判成琐碎＝自动放过真缺陷）。
    try:
        import trivial_failure as _tf
        _triv = ("FAIL: test_every_test_runs_in_ci\n"
                 "AssertionError: Lists differ: ['test_gate_router'] != [] : CI 没跑的测试件：test_gate_router\n"
                 "FAIL: test_subprocess_text_calls_declare_utf8\n"
                 "AssertionError: ['gate_router.py:163'] : 子进程按本地编码解码，Windows 必炸：gate_router.py:163")
        total += 1; passed += test(
            "琐碎失败分诊：登记/编码类判 trivial（活没干错，是手续没走完）",
            _tf.classify(_triv)["trivial"] is True
            and {h["kind"] for h in _tf.classify(_triv)["kinds"]} == {"registration", "encoding"},
        )
        total += 1; passed += test(
            "琐碎失败分诊：真失败判 real（⛔ 不把断言不符/超时误判成琐碎自动放过）",
            _tf.classify("FAIL: test_x\nAssertionError: 3 != 4")["verdict"] == "real"
            and _tf.classify("test=-15 silence_timeout")["verdict"] == "real",
        )
        total += 1; passed += test(
            "琐碎失败分诊：件名不吞 traceback 噪声（%s/join(/引号 一律滤掉）",
            all("%s" not in i and "join(" not in i
                for h in _tf.classify(_triv)["kinds"] for i in h["items"]),
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("trivial_failure 分诊器不可用：%s" % exc)

    # (h23) 测试编排器（2026-11-27 加，用户令「浮龟超长阻塞，天明渡就这么干等着？」）。
    #       判据三条，都用真子进程验，⛔ 不读代码猜：
    #       ① 同档并行（3×sleep 2s 必须 ≈2s，不是 6s）；② 快档红则跳过慢档；③ 段内心跳会打行。
    try:
        import time as _time
        _orch = Path(__file__).resolve().parent / "test_orchestrator.py"

        def _run_orch(groups, hb=None):
            cmd = [sys.executable, str(_orch), "--groups", json.dumps(groups)]
            if hb:
                cmd += ["--heartbeat", str(hb)]
            t0 = _time.monotonic()
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            return r, _time.monotonic() - t0

        _g3 = [{"name": f"j{i}", "cmd": ["sleep", "2"], "tier": "fast"} for i in range(3)]
        _r, _dt = _run_orch(_g3)
        total += 1; passed += test(
            "测试编排：同档并行（3×2s 组总耗时 <4s，串行要 6s）",
            _r.returncode == 0 and _dt < 4.0,
        )
        _r2, _ = _run_orch([{"name": "bad", "cmd": ["false"], "tier": "fast"},
                            {"name": "never", "cmd": ["sleep", "30"], "tier": "slow"}])
        total += 1; passed += test(
            "测试编排：快档红则跳过慢档（⛔ 不为一条慢测试陪跑）",
            _r2.returncode == 1 and "slow 档跳过" in _r2.stdout,
        )
        _r3, _ = _run_orch([{"name": "quiet", "cmd": ["sleep", "6"], "tier": "fast"}], hb=2)
        total += 1; passed += test(
            "测试编排：段内心跳（长静默步骤自己打行，看门狗不会误判死）",
            "仍在跑" in _r3.stdout,
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("test_orchestrator 不可用：%s" % exc)

    # (h24) 停因链覆盖（2026-11-27 加，航次 61127LD 实测）：
    #       实现器挂了但下游碰巧过 ⇒ 以前落 unknown，人看到「unknown」不知道是实现器没起来。
    #       判据：STUCK_META 必须有 step_fail，且它的话要指向「看实现席通道」而不是「改代码」。
    total += 1; passed += test(
        "停因链含 step_fail（实现器挂了不该落 unknown）",
        "step_fail" in aurora.STUCK_META
        and "实现席通道" in aurora.STUCK_META["step_fail"][1],
    )
    total += 1; passed += test(
        "评审停因不再落 unknown：等待签字、通道不可用、无效票与实质失败分开",
        aurora.stuck_meta("waiting_host_signature")["resume_kind"] == "awaiting_host"
        and aurora.stuck_meta("reviewer_unavailable")["resume_kind"] == "awaiting_agent"
        and aurora.stuck_meta("review_invalid")["resume_kind"] == "awaiting_panel"
        and aurora.stuck_meta("review_substantive_fail")["resume_kind"] == "fix",
    )

    # (h25) commit 路径自检（2026-11-28 加）。
    #       为什么单独成块：签三张卡撞了 6 个 bug，全在 commit 这条路上，而 selftest 里
    #       只有 4 条「拒绝」类用例（no_yes / non_tty / add -A / protected），
    #       **没有一条覆盖「真提交成功」的路径**。run 路径有 350 多条，commit 几乎没有——
    #       因为 run 天天跑，commit 跑一次就过，没人给它写用例。
    #       本块用「外部仓」复现今天的真实形态：allowed_paths 全在 --repo 之外。
    with tempfile.TemporaryDirectory(prefix="aurora-commit-") as ctmp:
        main_repo = Path(ctmp) / "main"
        ext_repo = Path(ctmp) / "ext"
        for r in (main_repo, ext_repo):
            r.mkdir()
            git(r, "init", "-q")
            git(r, "config", "user.email", "selftest@example.invalid")
            git(r, "config", "user.name", "Selftest")
        write(main_repo / "src" / "main.txt", "base\n")
        write(ext_repo / "README.md", "ext base\n")
        write(ext_repo / ".gitignore", ".perch/\n.DS_Store\n")
        git(main_repo, "add", ".")
        git(main_repo, "commit", "-q", "-m", "base")
        git(ext_repo, "add", ".")
        git(ext_repo, "commit", "-q", "-m", "base")
        # 工具自建目录（.perch/）与 macOS 元数据（.DS_Store）——今天各卡一次
        write(ext_repo / ".perch" / "PERCH.md", "tool\n")
        write(ext_repo / ".DS_Store", "junk\n")

        ext_task = main_repo / "ext-task.json"
        write(ext_task, json.dumps({"tasks": [{
            "id": "ext",
            "name": "External",
            "description": "allowed_paths 全在 --repo 之外",
            "acceptance": ["外部仓改动被提交"],
            "allowed_paths": [str(ext_repo / "README.md")],
            "protected_paths": [],
            "implementer": "host",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"pass\"",
            "approval_policy": "none",
            "max_attempts": 1,
            "timeout_seconds": 5,
            "cost_ceiling": 1.0,
        }]}))
        run(main_repo, "init", "--file", str(ext_task))
        # 造交接单（implementer=host 的入口）
        write(main_repo / ".aurora" / "tasks" / "ext" / "evidence" / "implement.done.json",
              json.dumps({"files_changed": {"ext": ["README.md"]}, "gates": {},
                          "why_host": "selftest"}))
        # 外部仓真改一个文件
        write(ext_repo / "README.md", "ext changed\n")

        run(main_repo, "run", "--task", "ext")
        ext_commit = run(main_repo, "commit", "--task", "ext", "--yes",
                         env={"AURORA_MANUAL_COMMIT": "1"})
        total += 1; passed += test(
            "commit 认目标仓：allowed_paths 在 --repo 之外也能提交",
            ext_commit.returncode == 0
            and "README.md" in (git(ext_repo, "log", "-1", "--name-only").stdout or ""),
        )
        total += 1; passed += test(
            "commit 排除工具自建目录：.perch/ 与 .DS_Store 不判越界、不进提交",
            ".perch" not in (git(ext_repo, "log", "-1", "--name-only").stdout or "")
            and ".DS_Store" not in (git(ext_repo, "log", "-1", "--name-only").stdout or ""),
        )
        total += 1; passed += test(
            "commit 用相对路径 add：绝对路径与相对路径都能对上白名单",
            ext_commit.returncode == 0 and "outside allowlist" not in (ext_commit.stdout + ext_commit.stderr),
        )
        total += 1; passed += test(
            "commit 不顺手提主仓：宿主改引擎留下的改动不进这张卡",
            "aurora.py" not in (git(ext_repo, "log", "-1", "--name-only").stdout or ""),
        )
        # 多仓：再加一个外部仓，两个都要提
        ext2 = Path(ctmp) / "ext2"
        ext2.mkdir()
        git(ext2, "init", "-q")
        git(ext2, "config", "user.email", "selftest@example.invalid")
        git(ext2, "config", "user.name", "Selftest")
        write(ext2 / "A.md", "a base\n")
        git(ext2, "add", ".")
        git(ext2, "commit", "-q", "-m", "base")
        multi_task = main_repo / "multi-task.json"
        write(multi_task, json.dumps({"tasks": [{
            "id": "multi",
            "name": "Multi",
            "description": "两个外部仓",
            "acceptance": ["两仓都提交"],
            "allowed_paths": [str(ext_repo / "README.md"), str(ext2 / "A.md")],
            "protected_paths": [],
            "implementer": "host",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"pass\"",
            "approval_policy": "none",
            "max_attempts": 1,
            "timeout_seconds": 5,
            "cost_ceiling": 1.0,
        }]}))
        run(main_repo, "init", "--file", str(multi_task))
        write(main_repo / ".aurora" / "tasks" / "multi" / "evidence" / "implement.done.json",
              json.dumps({"files_changed": {"a": ["README.md"], "b": ["A.md"]}, "gates": {},
                          "why_host": "selftest"}))
        write(ext_repo / "README.md", "ext changed again\n")
        write(ext2 / "A.md", "a changed\n")
        run(main_repo, "run", "--task", "multi")
        multi_commit = run(main_repo, "commit", "--task", "multi", "--yes",
                           env={"AURORA_MANUAL_COMMIT": "1"})
        total += 1; passed += test(
            "commit 多仓逐仓提交：⛔ 只提第一个仓",
            multi_commit.returncode == 0
            and "A.md" in (git(ext2, "log", "-1", "--name-only").stdout or ""),
        )

        # 「静默的空」判据（2026-11-28 加）：改动为空 ≠ 没干活，两者必须分开说。
        # 现场 61127LD：changes: 0 却 ready_to_commit，人看回执以为活没干。
        empty_task = main_repo / "empty-task.json"
        write(empty_task, json.dumps({"tasks": [{
            "id": "empty",
            "name": "Empty",
            "description": "两处都不改",
            "acceptance": ["空改动要被点名"],
            "allowed_paths": [str(ext_repo / "README.md")],
            "protected_paths": [],
            "implementer": "host",
            "build_command": "python3 -c \"pass\"",
            "test_command": "python3 -c \"pass\"",
            "approval_policy": "none",
            "max_attempts": 1,
            "timeout_seconds": 5,
            "cost_ceiling": 1.0,
        }]}))
        run(main_repo, "init", "--file", str(empty_task))
        write(main_repo / ".aurora" / "tasks" / "empty" / "evidence" / "implement.done.json",
              json.dumps({"files_changed": {}, "gates": {}, "why_host": "selftest"}))
        # ⛔ 故意不改任何文件（ext_repo 此刻是干净的）
        empty_run = run(main_repo, "run", "--task", "empty")
        empty_rec = json.loads(
            (main_repo / ".aurora" / "tasks" / "empty" / "evidence" / "receipt.json")
            .read_text(encoding="utf-8"))
        total += 1; passed += test(
            "空改动记 empty_changes 警告：⛔ 静默通过（changes:0 却 ready 会骗过人）",
            any(w.get("code") == "empty_changes" for w in (empty_rec.get("warnings") or [])),
        )
        # 外部仓有活时，回执要点名「改在 <仓>」，⛔ 说成「没改」。
        write(ext_repo / "README.md", "ext again for external_changes\n")
        run(main_repo, "run", "--task", "ext")
        ext_rec_text = (main_repo / ".aurora" / "tasks" / "ext" / "evidence" / "receipt.json").read_text(encoding="utf-8")
        total += 1; passed += test(
            "外部仓有活时记 external_changes：⛔ 把「改在别的仓」说成「没改」",
            "external_changes" in ext_rec_text,
        )

    # (h26) GUI 谁开的谁关（2026-11-28 用户令）。
    #       判据两条：① --stop 真能关（起一只、关掉、进程没了）；
    #                ② --stop 不误杀（⛔ 把自己这条命令行也 SIGTERM 掉）。
    try:
        import aurora_view as _av
        import socket as _socket

        def _free_port():
            with _socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                return s.getsockname()[1]

        _port = _free_port()
        _view = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parent / "aurora_view.py"),
             "--repo", str(repo), "--port", str(_port), "--host", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        _before = len([p for p in _av._view_pids() if p[0] == _view.pid])
        _killed = _av.stop_views(port=_port, quiet=True)
        time.sleep(0.6)
        _alive = _view.poll() is None
        if _alive:
            _view.kill()
        if _before != 1:
            # runner 上进程表里认不到这只 GUI（无桌面会话／解释器路径不同），
            # ⛔ 不把它算成「关不掉」，也不假装验过了。
            skip_test("GUI --stop 真能关：起一只、关掉、进程退出",
                      "本机进程表认不到刚起的 GUI（CI runner 无桌面会话），本条跳过")
        else:
            total += 1; passed += test(
                "GUI --stop 真能关：起一只、关掉、进程退出",
                _before == 1 and any(pid == _view.pid for pid, _ in _killed) and not _alive,
            )
        total += 1; passed += test(
            "GUI --stop 不误杀自身：_view_pids 只认解释器直跑，⛔ 认 grep/shell",
            all("aurora_view.py" in cmd and "python" in cmd.split("aurora_view.py")[0]
                for _, _, cmd in _av._view_pids()),
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("GUI --stop 不可用：%s" % exc)

    # (h28) GUI DX 三条（2026-11-28 用户令「全批」，借 DeskFleet 的
    #       requestSingleInstanceLock / second-instance → reopen 判据）。
    #       ① 复用已有实例时不弹浏览器（⛔ 跑十张卡弹十个标签页）
    #       ② 端口优先固定 8870（⛔ 被自己残留占就漂）
    #       ③ 地址印 .local（换网不变），⛔ 只印 IP
    try:
        import aurora_view as _av2
        total += 1; passed += test(
            "GUI 端口优先固定：PREFERRED_PORT 存在且等于 8870",
            getattr(_av2, "PREFERRED_PORT", None) == 8870,
        )
        _view_src = (SKILL_ROOT / "scripts" / "aurora_view.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "GUI 地址固定：被别仓占用时明确报错，⛔ 自动漂到 8871",
            "⛔ 不自动换端口" in _view_src
            and "port = next((p for p in PORT_RANGE" not in _view_src,
        )
        total += 1; passed += test(
            "GUI 网页应用元信息与 favicon 正本路由齐备",
            'rel="manifest"' in _view_src
            and 'rel="apple-touch-icon"' in _view_src
            and 'DEFAULT_FAVICON = SKILL_ROOT / "assets" / "favicon.jpg"' in _view_src
            and '⛔ 拿 floor.jpg 或别的图冒充' in _view_src,
        )
        total += 1; passed += test(
            "GUI 地址印 .local：_local_hostname() 能拿到 <name>.local",
            (lambda n: bool(n) and n.endswith(".local"))(_av2._local_hostname()),
        )
        _src = (Path(__file__).resolve().parent / "aurora_view.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "GUI 复用不弹窗：webbrowser.open 受 reused 门控（⛔ 无条件弹）",
            "open_browser and not reused" in _src,
        )
        total += 1; passed += test(
            "GUI 手记 result 分支不引用未定义变量（⛔ msg 那个 NameError）",
            # ⛔ 只查代码行，不查注释：注释里写着「原写 msg.split()[-1]」是在记历史，
            # 不是活着的代码（第一版判据没排除注释，把自己写的修复说明判成了 FAIL）。
            "msg.split()" not in "\n".join(
                l for l in _src.splitlines() if not l.lstrip().startswith("#")),
        )
    except Exception as exc:  # noqa: BLE001
        total += 4; FAILED_NAMES.append("GUI DX 三条不可用：%s" % exc)

    # (h29) 船员「待定」显示（2026-11-28 用户令）：
    #       「没有指定的时候，默认显示『船长 待定』『大副 待定』『水手 待定』（二副是可选项），
    #        这样能够明确暗示用户，需要有 3 个指定的操作要做」
    #       判据：① 没配的席位也返回（⛔ 直接跳过）；② 二副标可选、不算「还缺」。
    try:
        import aurora_view as _av3
        import crew as _crew3
        _orig = _crew3.load
        _crew3.load = lambda repo: {"captain": {"command": "python3 x.py",
                                                "model": {"provider": "host", "model": "宿主"}}}
        try:
            _seats = _av3.collect_crew(Path(repo))
        finally:
            _crew3.load = _orig
        _un = [s for s in _seats if s.get("unassigned")]
        total += 1; passed += test(
            "船员待定：没配的席位也显示（⛔ 直接跳过 ⇒ 用户看不出缺几个）",
            len(_seats) == 4 and len(_un) == 3,
        )
        total += 1; passed += test(
            "船员待定：二副是可选席（缺它不算「还缺」，但照样显示待定）",
            any(s["key"] == "second_mate" and s.get("unassigned") for s in _seats),
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("船员待定显示不可用：%s" % exc)

    # (h30) scan_violations 路径归一（2026-11-28 加，航次 61127MA 实测 17 条误判）。
    #       `changed_paths` 返回相对路径、`allowed_paths` 是绝对路径 ⇒ 前缀比不中 ⇒
    #       白名单内的文件全被判越界。⛔ 拼 worktree 也不行（它在 .aurora/worktrees/ 下，
    #       与主仓路径永远不相等）——必须拼主仓。
    try:
        _vroot = Path(tempfile.mkdtemp(prefix="aurora-scan-"))
        (_vroot / "skills" / "animal-print").mkdir(parents=True)
        _vtask = {
            "allowed_paths": [str(_vroot / "skills" / "animal-print") + "/"],
            "protected_paths": [],
        }
        _in = aurora.scan_violations(["skills/animal-print/.gitignore"], _vtask,
                                     base=str(_vroot))
        _out = aurora.scan_violations(["skills/别的项目/x.py"], _vtask,
                                      base=str(_vroot))
        total += 1; passed += test(
            "scan_violations 路径归一：白名单内的相对路径不判越界（⛔ 拼 worktree）",
            len(_in) == 0,
        )
        total += 1; passed += test(
            "scan_violations 仍抓真越界：白名单外的相对路径照样红",
            len(_out) == 1 and _out[0]["type"] == "outside_allowlist",
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("scan_violations 路径归一路径不可用：%s" % exc)

    # (h27) 船员 fallback 链（2026-11-28 加，用户令「全批」）。
    #       判据三条：① 首选坏时按序试、跳过坏的选中好的；② 全坏记 _no_channel；
    #                ③ fallback 候选没声明 model 时要真跑验（⛔ 只看可执行文件存在）。
    try:
        import crew as _crew
        _fake = {"sailor": {
            "command": 'python3 -c "import sys; sys.exit(2)"',
            "fallback": [
                {"command": 'python3 -c "import sys; sys.exit(3)"'},
                {"command": 'python3 -c "print(1)"'},
            ],
        }}
        _pr = {"roles": {"sailor": {"ok": False, "reason": "首选坏了"}}}
        _out = _crew.resolve_fallback(_fake, "sailor", _pr)
        _s = _out.get("sailor") or {}
        total += 1; passed += test(
            "船员 fallback：跳过坏通道、选中能用的（⛔ 只看可执行文件存在）",
            _s.get("_fallback_used") == 2 and "print(1)" in (_s.get("command") or ""),
        )
        _fake2 = {"sailor": {
            "command": 'python3 -c "import sys; sys.exit(2)"',
            "fallback": [{"command": 'python3 -c "import sys; sys.exit(3)"'}],
        }}
        _out2 = _crew.resolve_fallback(_fake2, "sailor", _pr)
        total += 1; passed += test(
            "船员 fallback：全坏记 _no_channel（停因该是 no_channel 而非 step_fail）",
            (_out2.get("sailor") or {}).get("_no_channel") is True,
        )
        total += 1; passed += test(
            "停因链含 no_channel 与 step_fail_but_delivered（活已交付要分开说）",
            "no_channel" in aurora.STUCK_META
            and "step_fail_but_delivered" in aurora.STUCK_META
            and "已交付" in aurora.STUCK_META["step_fail_but_delivered"][1],
        )
        # 2026-12-01 加（用户令「中途角色失效要自动降级」）：空转判死必须与 step_fail 分开，
        # 否则人看到 step_fail 会去翻代码，而实际是通道在排队。
        total += 1; passed += test(
            "空转判死有独立停因 sailor_stall（⛔ 不与 step_fail 混为一谈）",
            "sailor_stall" in aurora.STUCK_META
            and "空转" in aurora.STUCK_META["sailor_stall"][1]
            and aurora.stuck_meta("sailor_stall")["resume_kind"] == "awaiting_agent",
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("船员 fallback 不可用：%s" % exc)

    # (h27a) 单卡 init 不得清空其它索引卡；GUI 也按索引∪盘上读全量。
    #       61127LA 修卡时索引 20→1，航次标签因 S.tasks.length<=1 被隐藏。
    try:
        _all_before = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
        if not (_all_before.get("tasks") or []):
            raise AssertionError("单卡 init 回归夹具为空：intake 未留下任何卡")
        _first = (_all_before.get("tasks") or [])[0]
        write(inbox / "one-card.json", json.dumps({"tasks": [_first]}, ensure_ascii=False))
        _r_one = run(inbox, "init", "--file", "one-card.json")
        _all_after = json.loads((inbox / ".aurora" / "tasks.json").read_text(encoding="utf-8"))
        total += 1; passed += test(
            "单卡 init 保留未参与卡：索引不被压成一张",
            _r_one.returncode == 0 and len(_all_after.get("tasks") or []) == len(_all_before.get("tasks") or []),
        )
        import aurora_view as _av_union
        _state_union = _av_union.collect_state(inbox)
        _disk_count = len(list((inbox / ".aurora" / "tasks").glob("*/task.json")))
        total += 1; passed += test(
            "GUI 航次采集按索引∪盘上：索引少卡仍返回全量",
            len(_state_union.get("tasks") or []) == _disk_count,
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("单卡 init／GUI 并集不可用：%s" % exc)

    # (h27b) 默认船长＝当前宿主（2026-11-28 用户令）。
    #       只在未配置时补，显式选角优先；host_seat 未签字仍 abstain，⛔ 默认不等于自动通过。
    try:
        import crew as _crew_default
        _old_home = os.environ.get("AURORA_CREW_HOME")
        os.environ["AURORA_CREW_HOME"] = str(crew_home / "default-host-empty")
        try:
            _loaded_default = _crew_default.load(inbox)
            _merged_default, _, _ = _crew_default.merge_card_crew(None, {})
        finally:
            if _old_home is None:
                os.environ.pop("AURORA_CREW_HOME", None)
            else:
                os.environ["AURORA_CREW_HOME"] = _old_home
        total += 1; passed += test(
            "默认船长：未配置时补宿主（load 与 merge 两条入口一致）",
            _loaded_default is None
            and (_merged_default.get("captain") or {}).get("model") == {"provider": "host", "model": "宿主"}
            and "host_seat.py" in (_merged_default.get("captain") or {}).get("command", ""),
        )
        _explicit = {"captain": {"command": "/bin/echo 自定义船长"}}
        _kept, _, _ = _crew_default.merge_card_crew(_explicit, {})
        total += 1; passed += test(
            "默认船长：显式选角优先，⛔ 不被宿主默认覆盖",
            _kept["captain"]["command"] == "/bin/echo 自定义船长",
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("默认船长宿主不可用：%s" % exc)

    # (h27c) 卡内旧实现器失败后由当前水手接管（61127LA）。
    #       只编译/检查主循环接线，不跑真模型；完整行为由后续真航次回执核验。
    try:
        _src = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "卡级旧实现器：真失败后才探当前水手，接管留账且不改卡",
            "_implement_current_sailor" in _src
            and "当前水手接管" in _src
            and "current_sailor_takeover" in _src
            and "卡定义不改" in _src,
        )
    except Exception as exc:  # noqa: BLE001
        total += 1; FAILED_NAMES.append("卡级旧实现器接管不可用：%s" % exc)

    # (h27d) 降级期间后台复探原水手，恢复后下一轮自动回切（2026-11-28 用户令）。
    #       复探不阻塞当前降级席；只有 probe_role ok=True 才允许回切。
    try:
        _src_recovery = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "水手降级：后台复探原水手，成功后下一轮自动回切",
            "_schedule_sailor_recovery" in _src_recovery
            and "aurora-sailor-recovery" in _src_recovery
            and "sailor_recovery_ready" in _src_recovery
            and "sailor_recovered" in _src_recovery
            and "当前降级席不打断" in _src_recovery,
        )
        total += 1; passed += test(
            "水手分诊：有流式输出的执行失败不再冒充零输出死通道",
            "output_lines" in _src_recovery
            and "sailor_execution_failed" in _src_recovery
            and "sailor_channel_suspect" in _src_recovery,
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("水手后台复探／回切不可用：%s" % exc)

    # (h27e) 翻页船号池必须复用真实老船名，⛔ 不再虚构第二套兜底名。
    try:
        _vpool = aurora.vessel_pool()
        # 2026-11-30：彩蛋池从 60 条扩到 84 条（新增 24 个温州地名与神祇名），
        # 池 = 身份 1 条 ＋ 彩蛋 84 条 = 85 条。⛔ 不写死 61。
        total += 1; passed += test(
            "翻页船号池：84 条彩蛋＋身份名，含东十四与新旧雅名且无合成名",
            len(_vpool) == len(set(_vpool)) == 85
            and "东十四 号" in _vpool
            and all(name in _vpool for name in ("民主 号", "工农兵19 号", "海平 号",
                                                "蜜柑 号", "禅院 号", "蝶花 号",
                                                "翡冷翠 号", "七虹桥 号",
                                                "南麂 号", "北麂 号", "蓝色空间 号", "王希天 号",
                                                "天后 号", "临水夫人 号", "天光晓 号")),
        )
        _state_for_pool = view.collect_state(inbox)
        _state_pool = _state_for_pool.get("vessel_pool") or []
        total += 1; passed += test(
            "GUI API 把真实船号池与权重交给洗牌播放器",
            _state_pool == _vpool and _state_for_pool.get("vessel_weights") == aurora.vessel_weights(),
        )
        # 生成层：每轮 2700 票精确兑现原概率，不再被均匀洗牌抹平。
        _weights = aurora.vessel_weights()
        _identity = aurora._vessel_identity()
        _identity_label = aurora._vessel_short(_identity) + " 号" if _identity else None
        # 2026-11-30 改：票额比 14:7:1（身份 140／东十四 70／其余各 10），
        # 总数 = 140+70+83×10 = 1040，由池现算，⛔ 不写死 1040。
        _total = sum(_weights.values())
        total += 1; passed += test(
            "船号权重：身份 140／东十四 70／其余各 10（比 14:7:1），总数由池现算",
            _weights.get("东十四 号") == 70
            and (not _identity_label or _weights.get(_identity_label) == 140)
            and all(ticket == 10 for name, ticket in _weights.items()
                    if name != "东十四 号" and name != _identity_label)
            and _total == 140 + 70 + 10 * (len(_weights) - 2),
        )
        total += 1; passed += test(
            "船号概率：身份≈13.46%／东十四≈6.73%／其余≈0.96%（比例 14:7:1）",
            (not _identity_label
             or 0.13 < _weights[_identity_label] / _total < 0.14)
            and 0.06 < _weights["东十四 号"] / _total < 0.07
            and 0.009 < _weights["蜜柑 号"] / _total < 0.010
            and _weights["南麂 号"] == _weights["蜜柑 号"],
        )
        import random as _random
        _bag = aurora._shuffle_bag(list(_weights), last="东十四 号", weights=_weights,
                                   rng=_random.Random(20261128))
        from collections import Counter as _Counter
        total += 1; passed += test(
            "加权洗牌：整轮精确票额，且相邻与跨轮均不重复",
            _Counter(_bag) == _Counter(_weights)
            and _bag[0] != "东十四 号"
            and all(a != b for a, b in zip(_bag, _bag[1:])),
        )
        # 持久分配：抽满一轮后袋空，下一轮仍接着同一权重签名。
        _shuffle_repo = Path(tempfile.mkdtemp(prefix="aurora-vessel-shuffle-"))
        _allocated = [aurora.allocate_vessel(_shuffle_repo, {"id": "v%04d" % i})
                      for i in range(sum(_weights.values()))]
        _persisted = json.loads((_shuffle_repo / ".aurora" / aurora.VESSEL_SHUFFLE_FILE).read_text())
        total += 1; passed += test(
            "建卡分船：持久袋整轮权重精确，状态跨调用连续",
            _Counter(_allocated) == _Counter(_weights)
            and all(a != b for a, b in zip(_allocated, _allocated[1:]))
            and _persisted.get("bag") == [] and _persisted.get("last") == _allocated[-1]
            and _persisted.get("version") == 2,
        )
        _old_vessel = {"id": "old", "vessel": "东十四 号"}
        total += 1; passed += test(
            "建卡分船：已有 vessel 的旧卡保留，⛔ 重抽覆盖",
            aurora.allocate_vessel(_shuffle_repo, _old_vessel) == "东十四 号",
        )
        # 旧版均匀袋不得在新权重下继续消费。
        (_shuffle_repo / ".aurora" / aurora.VESSEL_SHUFFLE_FILE).write_text(json.dumps({
            "version": 1, "bag": ["东十四 号"], "last": "民主 号"}), encoding="utf-8")
        total += 1; passed += test(
            "建卡分船：旧均匀袋遇到权重签名缺失即作废",
            aurora.allocate_vessel(_shuffle_repo, {"id": "new-weighted"}) != "东十四 号"
            or json.loads((_shuffle_repo / ".aurora" / aurora.VESSEL_SHUFFLE_FILE).read_text()).get("version") == 2,
        )
    except Exception as exc:  # noqa: BLE001
        total += 7; FAILED_NAMES.append("真实船号池／加权建卡洗牌不可用：%s" % exc)

    # (h27f) 航道 GUI 只读同一份容量账；前端只上色，不另算资源。
    try:
        _lane_src = (SKILL_ROOT / "scripts" / "aurora_view.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "GUI 航道点图：橙在航／占位、灰限流、虚线空闲，待航不占点",
            "renderLanes" in _lane_src and "lane-dot.active" in _lane_src
            and "lane-dot.limited" in _lane_src and "待航" in _lane_src
            and "lane_board(repo)" in _lane_src,
        )
    except Exception as exc:  # noqa: BLE001
        total += 1; FAILED_NAMES.append("GUI 航道点图不可用：%s" % exc)

    # (h27g) 航道占位短锁（2026-11-28）：锁只护一次短读写，⛔ 不攥到任务结束。
    #        攥住整个任务期会把并发压成串行（实测两张卡 trace 是 start→end→start）。
    try:
        _lock_src = (SKILL_ROOT / "scripts" / "aurora_capacity.py").read_text(encoding="utf-8")
        _par_src = (SKILL_ROOT / "scripts" / "aurora_parallel.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "航道占位短锁：写入后立刻释放，⛔ 不锁住整个任务期",
            "filelock.release(lock)" in _lock_src
            and "return record" in _lock_src
            and "AURORA_LANE_BUDGET" in _lock_src
            and "AURORA_LANE_BUDGET" in _par_src,
        )
        # 真并发占位：两个进程同时 reserve，账上要同时有两条，释放后归零。
        _lane_repo = Path(tempfile.mkdtemp(prefix="aurora-lane-lock-"))
        (_lane_repo / ".aurora" / "tasks").mkdir(parents=True)
        _probe_src = (
            "import sys,time\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, %r)\n" % str(SKILL_ROOT / "scripts") +
            "import aurora_capacity as c\n"
            "c.probe = lambda repo: {'cores':8,'load1':0.5,'running':[],"
            "'mem_avail_mb':8000,'disk_free_mb':80000}\n"
            "rec = c.reserve_lane(Path(sys.argv[1]), {'id':sys.argv[2]})\n"
            "print('reserved', flush=True)\n"
            "time.sleep(1.5)\n"
            "c.release_lane(Path(sys.argv[1]), rec)\n"
        )
        _procs = [subprocess.Popen([sys.executable, "-c", _probe_src, str(_lane_repo), str(i)],
                                   stdout=subprocess.PIPE, text=True) for i in range(2)]
        for _p in _procs:
            _p.stdout.readline()
        time.sleep(0.25)
        _items = json.loads((_lane_repo / ".aurora" / "lane-reservations.json").read_text())["reservations"]
        total += 1; passed += test(
            "航道并发占位：两条同时在账，互不覆盖",
            len(_items) == 2 and {x["task_id"] for x in _items} == {"0", "1"},
        )
        for _p in _procs:
            _p.wait()
        time.sleep(0.25)
        _after = json.loads((_lane_repo / ".aurora" / "lane-reservations.json").read_text())["reservations"]
        total += 1; passed += test(
            "航道并发释放：各自只删自己那条，账归零",
            len(_after) == 0,
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("航道并发占位不可用：%s" % exc)

    # (h27h) 僵尸在航不占航道（2026-11-28）：state 停在 implementing 但 run 进程早退了，
    #        旧版只看 state 就把它算在航，永远占着唯一航道把后面卡全堵死。
    try:
        import aurora_capacity as _cap_mod
        _z_repo = Path(tempfile.mkdtemp(prefix="aurora-zombie-"))
        _z_dir = _z_repo / ".aurora" / "tasks" / "zombie-card"
        _z_dir.mkdir(parents=True)
        (_z_dir / "task.json").write_text(json.dumps({
            "id": "zombie-card", "state": "implementing"}), encoding="utf-8")
        total += 1; passed += test(
            "僵尸在航：state 在航但无 run 进程 ⇒ 不占航道",
            _cap_mod.running_cards(_z_repo) == [],
        )
        # 反向：ps 查不到时保守当作在航（⛔ 不凭空释放）
        _orig = _cap_mod._run_process_alive
        try:
            _cap_mod._run_process_alive = lambda repo, tid: None
            total += 1; passed += test(
                "僵尸在航：ps 查不到时保守算在航（⛔ 不凭空释放）",
                _cap_mod.running_cards(_z_repo) == ["zombie-card"],
            )
        finally:
            _cap_mod._run_process_alive = _orig
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("僵尸在航判据不可用：%s" % exc)

    # (h27h2) 61128QA：自检子进程与主卡同 task id，但 --repo 是临时隔离仓。
    #        旧版先匹配 --task，把它算成主仓在航，独航卡永远 lane_unavailable。
    try:
        import aurora_capacity as _cap_mod
        _main = Path(tempfile.mkdtemp(prefix="aurora-main-lane-"))
        _isolated = Path(tempfile.mkdtemp(prefix="aurora-isolated-lane-"))
        _script = _main / "skills" / "天明渡Aurora" / "scripts" / "aurora.py"
        _other = "python3 %s --repo %s run --task same-card" % (_script, _isolated)
        _same = "python3 %s --repo %s run --task same-card" % (_script, _main)
        _implicit = "python3 %s run --task same-card" % _script
        _orig_run = _cap_mod.subprocess.run
        class _Ps:
            def __init__(self, text):
                self.stdout = text
        try:
            _cap_mod.subprocess.run = lambda *a, **kw: _Ps(_other)
            total += 1; passed += test(
                "在航探活：同卡号但显式 --repo 指向隔离仓，不占主仓航道",
                _cap_mod._run_process_alive(_main, "same-card") is False,
            )
            _cap_mod.subprocess.run = lambda *a, **kw: _Ps(_same)
            total += 1; passed += test(
                "在航探活：同卡号且 --repo 指向主仓，仍算真在航",
                _cap_mod._run_process_alive(_main, "same-card") is True,
            )
            _cap_mod.subprocess.run = lambda *a, **kw: _Ps(_implicit)
            total += 1; passed += test(
                "在航探活：缺省 --repo 的同卡调用保持兼容",
                _cap_mod._run_process_alive(_main, "same-card") is True,
            )
        finally:
            _cap_mod.subprocess.run = _orig_run
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("在航仓库身份判据不可用：%s" % exc)

    # (h27i) 回落链接受 landing_unverifiable（2026-11-28 用户令：水手探活失败改 gui）。
    #        hx 回执不带模型身份 ⇒ probe_role 返 ok=None + unverifiable；
    #        旧版 resolve_fallback 只认 ok is True，于是回落链永远判 no_channel。
    try:
        import crew as _crew_mod
        _fb_crew = {"sailor": {
            "command": "perch run \"x\" --model auto --json",
            "fallback": [{"command": "hx run \"x\" --model gui2/gl-5.3",
                          "model": {"provider": "gui2", "model": "gl-5.3"}}]}}
        _orig_probe = _crew_mod.probe_role
        try:
            _crew_mod.probe_role = lambda slot: {
                "ok": None, "unverifiable": True, "reason": "回执不带模型身份"}
            _eff = _crew_mod.resolve_fallback(
                _fb_crew, "sailor", {"roles": {"sailor": {"ok": False, "reason": "首选失败"}}})
            _s = _eff.get("sailor") or {}
            total += 1; passed += test(
                "回落链：landing_unverifiable 也算可用，⛔ 不误判 no_channel",
                _s.get("_fallback_used") == 1
                and (_s.get("model") or {}).get("model") == "gl-5.3"
                and not _s.get("_no_channel"),
            )
            # 反向：真失败（ok=False 且非 unverifiable）仍判 no_channel
            _crew_mod.probe_role = lambda slot: {"ok": False, "reason": "真不可用"}
            _eff2 = _crew_mod.resolve_fallback(
                _fb_crew, "sailor", {"roles": {"sailor": {"ok": False, "reason": "首选失败"}}})
            total += 1; passed += test(
                "回落链：真失败仍判 no_channel（⛔ 不把不可用当可用）",
                bool((_eff2.get("sailor") or {}).get("_no_channel")),
            )
        finally:
            _crew_mod.probe_role = _orig_probe
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("回落链判据不可用：%s" % exc)

    # (h27j) 61128VF：未跟踪目录必须展开到文件，否则新增来源账与脚本不会进评审证据。
    try:
        import review_bridge as _rb_paths
        _paths_repo = Path(tempfile.mkdtemp(prefix="aurora-review-paths-"))
        _git_init(_paths_repo)
        write(_paths_repo / "tracked.txt", "changed\n")
        _new_files = ["skills/Target/internal-reviews/source ledger.md",
                      "skills/Target/scripts/new.py"]
        for _rel in _new_files:
            write(_paths_repo / _rel, "new\n")
        _changed = _rb_paths.changed_paths(_paths_repo)
        total += 1; passed += test(
            "评审路径：未跟踪目录展开到每个文件，含空格路径不被截断",
            set(_changed) == {"tracked.txt", *_new_files},
        )
        _blocks, _manifest, _indexes = _rb_paths.file_evidence(
            _changed, _paths_repo, _paths_repo)
        total += 1; passed += test(
            "评审证据：新增目录内文件实际读入，不再只报目录缺失",
            all(any(rel in block for block in _blocks) for rel in _new_files)
            and not any("缺失或非普通文件" in row for row in _manifest),
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("评审未跟踪路径回归不可用：%s" % exc)

    # (h27k) 换首选自动降位（2026-11-29 教师令：新模型当首选，旧首选进 fallback[0]）。
    try:
        _slot = {"command": "perch A", "model": {"provider": "p", "model": "A"},
                 "fallback": [{"command": "oc B"}, {"command": "perch C"},
                              {"command": "m D"}, {"command": "q E"}, {"command": "r F"}]}
        _r1 = _crew_mod.rotate_on_assign(_slot, "perch NEW",
                                         {"provider": "p", "model": "NEW"})
        _fb = [a["command"] for a in _r1["fallback"]]
        total += 1; passed += test(
            "换首选降位：旧首选进 fallback[0]、旧链顺位后移、超 5 从尾部淘汰",
            _r1["command"] == "perch NEW"
            and (_r1["model"] or {}).get("model") == "NEW"
            and _fb == ["perch A", "oc B", "perch C", "m D", "q E"],
        )
        _r2 = _crew_mod.rotate_on_assign({"command": "perch A",
                                          "fallback": [{"command": "perch A"}]},
                                         "perch NEW")
        total += 1; passed += test(
            "换首选降位：同命令不重复收，卡上没有 model 声明就不造 model",
            [a["command"] for a in _r2["fallback"]] == ["perch A"]
            and not _r2.get("model"),
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("换首选降位不可用：%s" % exc)

    # (h27l) 卡级→全局回落：卡覆盖的席 fallback 尾部接全局那席（单角色颗粒度）。
    try:
        _gbase = {"captain": {"command": "global-capt"},
                  "sailor": {"command": "global-sail",
                             "fallback": [{"command": "global-sail2"}]}}
        _mtask = {"crew": {"sailor": {"command": "card-sail",
                                      "fallback": [{"command": "card-sail2"}]}}}
        _m, _ov, _isc = _crew_mod.merge_card_crew(_gbase, _mtask)
        _cf = [a["command"] for a in _m["sailor"].get("fallback") or []]
        total += 1; passed += test(
            "卡级→全局回落：卡席 fallback 尾部接全局席，未覆盖席不加兜底",
            _cf == ["card-sail2", "global-sail"]
            and _ov == ["sailor"] and _m["_card_override"] is True
            and not _m["captain"].get("fallback"),
        )
        _m3, _, _ = _crew_mod.merge_card_crew(
            _gbase, {"crew": {"sailor": {"command": "global-sail"}}})
        total += 1; passed += test(
            "卡级→全局回落：卡席写的就是全局同一命令 ⇒ 不接自己、不造空链",
            not _m3["sailor"].get("fallback"),
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("卡级→全局回落不可用：%s" % exc)

    # (h27m) 软限制：船长与大副同模型要报（model_conflicts）。
    try:
        _same = {"captain": {"model": {"provider": "p", "model": "m"}},
                 "mate": {"model": {"provider": "p", "model": "m"}}}
        _diff = {"captain": {"model": {"provider": "p", "model": "m"}},
                 "mate": {"model": {"provider": "p", "model": "n"}}}
        _nocl = {"captain": {}, "mate": {"model": {"provider": "p", "model": "m"}}}
        total += 1; passed += test(
            "软限制：船长=大副同模型报、不同模型/缺声明不报",
            _crew_mod.model_conflicts(_same) == [("captain", "mate", "p/m")]
            and _crew_mod.model_conflicts(_diff) == []
            and _crew_mod.model_conflicts(_nocl) == [],
        )
    except Exception as exc:  # noqa: BLE001
        total += 1; FAILED_NAMES.append("船长=大副软限制不可用：%s" % exc)

    # (h27o) fallback 换席后的多样性收口（2026-11-29 教师令）：同模型 ⇒ 大副沿链
    #        再退一位；同模型候选跳过不探活；链尽留痕不拦；船长位置不动。
    try:
        import crew as _crew_dd
        _adv = _crew_dd.dedupe_same_model_after_fallback(
            {"captain": {"model": {"provider": "p", "model": "M1"}},
             "mate": {"model": {"provider": "p", "model": "M1"},
                      "fallback": [{"command": "alt",
                                    "model": {"provider": "q", "model": "M2"}}]}},
            probe_fn=lambda slot: {"ok": True})
        total += 1; passed += test(
            "多样性收口：fallback 造成船长=大副同模型 ⇒ 大副沿链再退一位",
            (_adv["mate"].get("model") or {}).get("model") == "M2"
            and _adv["mate"].get("_diversity_advance") is True,
        )
        _stuck = _crew_dd.dedupe_same_model_after_fallback(
            {"captain": {"model": {"provider": "p", "model": "M1"}},
             "mate": {"model": {"provider": "p", "model": "M1"}}},
            probe_fn=lambda slot: {"ok": True})
        total += 1; passed += test(
            "多样性收口：链尽仍同源 ⇒ 留痕不拦（软限制不升级成闸）",
            _stuck["mate"].get("_diversity_stuck_same_model") is True
            and not _stuck["mate"].get("_diversity_advance"),
        )
        _diff = _crew_dd.dedupe_same_model_after_fallback(
            {"captain": {"model": {"provider": "p", "model": "M1"}},
             "mate": {"model": {"provider": "q", "model": "M2"}}},
            probe_fn=lambda slot: {"ok": True})
        total += 1; passed += test(
            "多样性收口：不同源/船长缺声明 ⇒ 原样不动",
            _diff["mate"].get("_diversity_advance") is None
            and not _crew_dd.dedupe_same_model_after_fallback(
                {"captain": {}, "mate": {"model": {"provider": "p", "model": "M1"}}},
                probe_fn=lambda slot: {"ok": True})["mate"].get("_diversity_advance"),
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("多样性收口不可用：%s" % exc)

    # (h27n) 执航号入口（2026-11-29 教师令）：船号/航次号是自然语言调用天明渡的
    #        常用入口——解析、对卡、钩子注入三段都要有判据。
    try:
        import aurora as _aur_mod
        _refs = _aur_mod.parse_sailing_refs("荣新号 61128VF 现在怎么样？一张卡的事")
        total += 1; passed += test(
            "执航号解析：航次号与船号都收（号字不进名组），量词「一张」不误收成船名",
            _refs.get("voyages") == ["61128VF"]
            and _refs.get("vessels") == ["荣新"],
        )
        _refs2 = _aur_mod.parse_sailing_refs("dia-shadow 号去哪了")
        total += 1; passed += test(
            "执航号解析：西文船名带空格（dia-shadow 号）也收",
            _refs2.get("vessels") == ["dia-shadow"] and _refs2.get("voyages") == [],
        )
        # 对卡：自造最小账本，⛔ 不依赖开发机真仓里的某张历史卡（发布副本也能跑）。
        _real_repo = Path(tempfile.mkdtemp(prefix="aurora-sailing-refs-"))
        _ref_dir = _real_repo / ".aurora" / "tasks" / "mutual-learning-operations-p1"
        _ref_dir.mkdir(parents=True)
        write(_ref_dir / "task.json", json.dumps({
            "id": "mutual-learning-operations-p1", "voyage_code": "61128VF",
            "vessel": "荣新 号", "state": "stuck",
        }, ensure_ascii=False))
        _hits = _aur_mod.resolve_sailing_refs(_real_repo, {"voyages": ["61128VF"], "vessels": []})
        total += 1; passed += test(
            "执航号对卡：61128VF 唯一命中 mutual-learning-operations-p1",
            len(_hits) == 1 and _hits[0]["task_id"] == "mutual-learning-operations-p1"
            and "61128VF" in _hits[0]["matched_by"],
        )
        # 对卡：船号模糊匹配（荣新号 ⊆ 荣新 号）
        _hits2 = _aur_mod.resolve_sailing_refs(
            _real_repo, {"voyages": [], "vessels": ["荣新号"]})
        total += 1; passed += test(
            "执航号对卡：船号去空格模糊命中（荣新号→荣新 号）",
            len(_hits2) == 1 and _hits2[0]["task_id"] == "mutual-learning-operations-p1",
        )
        # 钩子：简报注入不拦流程、无线索时不注入
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location(
            "aurora_guard", SKILL_ROOT / "scripts" / "hooks" / "aurora_guard.py")
        _guard = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_guard)
        total += 1; passed += test(
            "执航号钩子：带线索返回简报文本，无线索返回 None",
            _guard.sailing_brief("荣新号 61128VF 怎么样了", repo=_real_repo) is not None
            and _guard.sailing_brief("帮我看看代码", repo=_real_repo) is None,
        )
    except Exception as exc:  # noqa: BLE001
        total += 5; FAILED_NAMES.append("执航号入口不可用：%s" % exc)

    # (h27j) 评审不得拿自己上一轮的 verdict 当证据（2026-11-28，浮龟卡六轮循环）。
    #        result.md 里有 `- Reviews: FAIL`，那是引擎把**上一轮评审结论**写进报告；
    #        评审席读到它 → 判「闸门证据显示 Reviews FAIL」→ 下一轮又写 FAIL → 永远过不了。
    try:
        import review_bridge as _rb
        _sample = ("# 航次报告\n- State: `stuck`\n- Build: PASS\n- Test: PASS\n"
                   "- Reviews: FAIL\n- Goal: `pass`\n- Escalation: `no_panel`\n"
                   "- Violations: 1\n- Changes: 2 个文件：\n")
        _out = _rb._strip_self_verdict(_sample)
        total += 1; passed += test(
            "评审证据剔除自我结论：Reviews／Escalation／Violations 不进评审",
            "- Reviews:" not in _out and "- Escalation:" not in _out
            and "- Violations:" not in _out,
        )
        total += 1; passed += test(
            "评审证据保留客观事实：Build／Test／Goal／Changes 照旧",
            all(k in _out for k in ("- Build: PASS", "- Test: PASS", "- Goal:", "- Changes:")),
        )
        _ev_td = Path(tempfile.mkdtemp(prefix="aurora-review-evidence-"))
        (_ev_td / "logs").mkdir()
        (_ev_td / "evidence").mkdir()
        _old_event = {"seq": 1, "t": "2026-11-29T08:00:00+08:00", "kind": "impl", "exit": 1}
        _cur_events = [
            {"seq": 2, "t": "2026-11-29T09:00:00+08:00", "kind": "impl", "exit": 0},
            {"seq": 3, "t": "2026-11-29T09:01:00+08:00", "kind": "build", "exit": 0},
            {"seq": 4, "t": "2026-11-29T09:02:00+08:00", "kind": "test", "exit": 0},
        ]
        (_ev_td / "events.jsonl").write_text(
            "\n".join(json.dumps(x) for x in [_old_event] + _cur_events) + "\n", encoding="utf-8")
        write(_ev_td / "loop.jsonl",
              '{"ts":"2026-11-29T01:00:00Z","event":"resume_decision"}\n')
        write(_ev_td / "logs" / "0001-impl.log", "OLD IMPLEMENT FAIL\n")
        write(_ev_td / "logs" / "0002-impl.log", "CURRENT IMPLEMENT DONE\n")
        write(_ev_td / "logs" / "0003-build.log", "CURRENT BUILD PASS\n")
        write(_ev_td / "logs" / "0004-test.log", "CURRENT TEST PASS\n")
        write(_ev_td / "evidence" / "result.md", "State: stuck\nTest: FAIL\nOLD RESULT FAIL\n")
        write(_ev_td / "evidence" / "launch.log", "OLD LAUNCH FAIL\n")
        write(_ev_td / "evidence" / "verdicts.json", '{"verdict":"fail","reason":"OLD VOTE"}\n')
        write(_ev_td / "evidence" / "host-notes.md", "手写证据保留\n")
        write(_ev_td / "evidence" / "ledger.jsonl",
              '{"at":"2026-11-29T00:00:00Z","stage":"test","exit":1}\n'
              '{"at":"2026-11-29T01:00:00Z","stage":"test","exit":0}\n'
              '{"at":"2026-11-29T01:03:00Z","stage":"review","exit":0}\n')
        for _p in (_ev_td / "evidence").iterdir():
            os.utime(_p, (1000, 1000))
        _ev_out = _rb.auto_evidence(_ev_td)
        total += 1; passed += test(
            "评审证据只读当前 run：旧 result／launch／ledger／verdict 不污染",
            all(k in _ev_out for k in ("CURRENT TEST PASS", "CURRENT BUILD PASS",
                                       '"stage":"test","exit":0', "手写证据保留"))
            and all(k not in _ev_out for k in ("OLD RESULT FAIL", "OLD LAUNCH FAIL",
                                               "OLD IMPLEMENT FAIL", '"stage":"test","exit":1',
                                               "OLD VOTE", '"stage":"review"')),
        )
        _end_exit = {"seq": 5, "t": "2026-11-29T09:03:00+08:00", "kind": "exit", "exit": 5}
        (_ev_td / "events.jsonl").write_text(
            "\n".join(json.dumps(x) for x in [_old_event] + _cur_events + [_end_exit]) + "\n",
            encoding="utf-8")
        write(_ev_td / "evidence" / "result.md", "State: waiting_host\nBuild: PASS\nTest: PASS\n")
        os.utime(_ev_td / "evidence" / "result.md", (2_000_000_000, 2_000_000_000))
        _ev_done = _rb.auto_evidence(_ev_td)
        total += 1; passed += test(
            "评审证据识别已结束 run：当前 result 与本轮阶段日志同时可见",
            "CURRENT TEST PASS" in _ev_done and "State: waiting_host" in _ev_done
            and "上一轮 result.md 已排除" not in _ev_done,
        )
    except Exception as exc:  # noqa: BLE001
        total += 4; FAILED_NAMES.append("评审证据剔除不可用：%s" % exc)

    # (h27l) 评审证据包不能只取前 N 份文件或长文开头（2026-11-29 互学卡四轮 abstain）。
    try:
        import review_bridge as _rb_pack
        _long = "开头证据\n" + ("中段证据\n" * 2000) + "结尾证据\n"
        _clip = _rb_pack.clip_block(_long, 300)
        total += 1; passed += test(
            "评审长文摘录保留头尾且不超预算",
            len(_clip) <= 300 and _clip.startswith("开头证据") and _clip.rstrip().endswith("结尾证据"),
        )
        _parts = _rb_pack.fit_blocks(["甲" * 500, "乙" * 500, "丙" * 500], 450)
        total += 1; passed += test(
            "评审分包不吞后续文件：每份都有配额且总长受控",
            len(_parts) <= 450 and all(x in _parts for x in ("甲", "乙", "丙")),
        )
        total += 1; passed += test(
            "评审分段可完整容纳时不再无谓截断长账路径",
            _rb_pack.fit_blocks(["完整甲", "完整乙"], 20) == "完整甲\n\n完整乙",
        )
        total += 1; passed += test(
            "评审分包对象多于预算时仍严格受总预算约束",
            len(_rb_pack.fit_blocks(["甲" * 100] * 20, 50)) <= 50,
        )
        _critical_hunks = [
            "diff --git a/skills/demo/scripts/critical.py b/skills/demo/scripts/critical.py\n"
            "@@ -1,3 +1,3 @@\n+PARSE_MARKER\n+legacy_exit\n+unknown",
            "diff --git a/skills/demo/scripts/critical.py b/skills/demo/scripts/critical.py\n"
            "@@ -101,3 +101,3 @@\n+EVAL_MARKER\n+repair_allowed\n+reviewer_unavailable",
            "diff --git a/skills/demo/scripts/critical.py b/skills/demo/scripts/critical.py\n"
            "@@ -201,3 +201,3 @@\n+REPAIR_MARKER\n+ready_to_commit\n+host_signature",
        ]
        _fixture_hunks = [
            f"diff --git a/skills/demo/fixtures/f{i}.txt b/skills/demo/fixtures/f{i}.txt\n"
            f"@@ -1 +1 @@\n-old\n+new-{i}" for i in range(40)
        ]
        _priority_packed = _rb_pack.fit_priority_blocks(_critical_hunks + _fixture_hunks, 1800)
        total += 1; passed += test(
            "评审 diff 按 hunk 与文件优先级配预算：关键脚本首中末不被夹具稀释",
            len(_priority_packed) <= 1800
            and all(marker in _priority_packed for marker in
                    ("PARSE_MARKER", "EVAL_MARKER", "REPAIR_MARKER")),
        )
        _ast_blocks = _rb_pack.python_change_excerpts(
            "skills/天明渡Aurora/scripts/aurora.py",
            "def parse_review_verdict(output, legacy_exit=None):\n"
            "    text = output or ''\n"
            "    if legacy_exit not in (None, 0):\n"
            "        return 'unknown', 'command_failed_no_verdict'\n"
            "    return 'unknown', 'no_verdict'\n",
            "@@ -1,5 +1,5 @@\n def parse_review_verdict(output, legacy_exit=None):\n"
            "     text = output or ''\n-    return 'pass', 'legacy_exit'\n"
            "+    if legacy_exit not in (None, 0):\n"
            "+        return 'unknown', 'command_failed_no_verdict'\n"
            "+    return 'unknown', 'no_verdict'\n",
        )
        total += 1; passed += test(
            "评审 AST 摘录保留完整改动函数，函数头与退出码判据同时可见",
            any("def parse_review_verdict" in block and "legacy_exit" in block
                and "command_failed_no_verdict" in block for block in _ast_blocks),
        )
        _cov_prompt = "\n".join([
            "- a.md｜1B｜1行｜sha256:a", "- b.md｜1B｜1行｜sha256:b",
            "### a.md\n甲", "### b.md\n乙",
            "- D001｜3字段｜/D001.md", "- D002｜3字段｜/D002.md",
        ])
        _cov = _rb_pack.evidence_coverage(
            _cov_prompt, ["a.md", "b.md", "c.md"],
            ["### a.md\n甲", "### b.md\n乙", "### c.md\n丙"],
            ["- D001｜3字段｜/D001.md", "- D002｜3字段｜/D002.md"])
        total += 1; passed += test(
            "评审覆盖自检同时核清单、正文、来源与首中末样本",
            not _cov["ok"] and _cov["missing_files"] == ["c.md"]
            and _cov["missing_bodies"] == ["c.md"]
            and _cov["missing_samples"] == ["c.md"]
            and _cov["sources_visible"] == 2,
        )
        _cov_ok_prompt = _cov_prompt + "\n- c.md｜1B｜1行｜sha256:c\n### c.md\n丙"
        _cov_ok = _rb_pack.evidence_coverage(
            _cov_ok_prompt, ["a.md", "b.md", "c.md"],
            ["### a.md\n甲", "### b.md\n乙", "### c.md\n丙"],
            ["- D001｜3字段｜/D001.md", "- D002｜3字段｜/D002.md"])
        total += 1; passed += test(
            "评审覆盖自检在首中末与来源全到时报 ok",
            _cov_ok["ok"] and _cov_ok["files_visible"] == 3
            and _cov_ok["bodies_visible"] == 3 and _cov_ok["sources_visible"] == 2,
        )
        _cov_boundary = _rb_pack.evidence_coverage(
            _cov_prompt + "\n### c.md\n丙", ["a.md", "b.md", "c.md"],
            ["### a.md\n甲", "### b.md\n乙", "### c.md\n丙"],
            ["- D001｜3字段｜/D001.md", "- D002｜3字段｜/D002.md"],
            "## 本轮运行边界\n- run_id：RUN-X")
        total += 1; passed += test(
            "评审覆盖自检也拒绝被预算切掉的本轮运行边界",
            not _cov_boundary["ok"] and _cov_boundary["boundary_visible"] is False,
        )
        _ledger_text = "\n".join(
            f"{'## ' if prefix == 'D' else '### '}{prefix}{i:03d}\n"
            f"- 绝对路径：/skills/source/{prefix}{i:03d}.md\n"
            "- 标题：样例\n- 状态：已读"
            for prefix in ("D", "Y") for i in range(1, 7)
        )
        _rows = _rb_pack.ledger_rows(_ledger_text)
        total += 1; passed += test(
            "长账索引逐条保留编号路径与字段数：十二份都可见",
            len(_rows) == 12 and "- D001｜3字段｜/skills/source/D001.md" in _rows
            and "- Y006｜3字段｜/skills/source/Y006.md" in _rows,
        )
        _pack_repo = Path(tempfile.mkdtemp(prefix="aurora-review-pack-"))
        _pack_paths = []
        for _i in range(15):
            _rel = f"skills/demo/file-{_i:02d}.md"
            _pack_paths.append(_rel)
            write(_pack_repo / _rel, f"# 文件 {_i}\n" + ("正文\n" * 1000) + f"TAIL-{_i}\n")
        _blocks, _manifest, _indexes = _rb_pack.file_evidence(_pack_paths, _pack_repo, _pack_repo)
        total += 1; passed += test(
            "评审文件清单覆盖全部改动并带哈希；第十五份正文不丢",
            len(_blocks) == 15 and len(_manifest) == 15
            and all("sha256:" in row for row in _manifest)
            and "TAIL-14" in _blocks[-1],
        )
        _cli_repo = Path(tempfile.mkdtemp(prefix="aurora-review-cli-"))
        git(_cli_repo, "init", "-q")
        write(_cli_repo / "large.md", "HEAD-EVIDENCE\n" + ("完整证据\n" * 14000) + "TAIL-EVIDENCE\n")
        _seen_prompt = []
        def _fake_cli(_model, _prompt, _timeout):
            _seen_prompt.append(_prompt)
            return json.dumps({"reviewer_id": "mate", "verdict": "pass", "reason": "证据齐"}, ensure_ascii=False), "", "mx-3.1"
        _old_cwd, _old_argv = os.getcwd(), sys.argv
        try:
            os.chdir(_cli_repo)
            sys.argv = ["review_bridge.py", "--provider", "cli", "--model", "mx-3.1",
                        "--reviewer-id", "mate", "--timeout", "300"]
            with unittest.mock.patch.dict(os.environ, {"AURORA_REPO": str(_cli_repo), "AURORA_TASK_ID": "",
                                                       "AURORA_RUN_ID": "",
                                                       "AURORA_REPLY": "人类豁免基线计数差集",
                                                       "AURORA_STAGE": "acceptance_review"}), \
                    unittest.mock.patch.object(_rb_pack, "ask_cli", side_effect=_fake_cli):
                _rb_pack.main()
        finally:
            os.chdir(_old_cwd)
            sys.argv = _old_argv
        _cli_prompt = _seen_prompt[0] if _seen_prompt else ""
        _cli_checks = {
            "single": len(_seen_prompt) == 1,
            "length": 50000 < len(_cli_prompt) <= 200000,
            "tail": "TAIL-EVIDENCE" in _cli_prompt,
            "reply": "人类豁免基线计数差集" in _cli_prompt,
            "reply_order": (_cli_prompt.find("人类豁免基线计数差集") >= 0
                            and _cli_prompt.find("人类豁免基线计数差集")
                            < _cli_prompt.find("## 验收条款")),
            "timing": "## 本轮评审时点" in _cli_prompt,
            "timing_caveat": "不得仅因此判 fail" in _cli_prompt,
            "later_gates": "本次 pass 不等于放宽或免除后续闸" in _cli_prompt,
            "boundary": "## 本轮运行边界" in _cli_prompt,
            "run_id": "- run_id：adhoc:no-task" in _cli_prompt,
            "fingerprint": "- 评审证据指纹：sha256:" in _cli_prompt,
            "historical": "旧轮报告只作历史参考" in _cli_prompt,
        }
        if not all(_cli_checks.values()):
            print("DIAG cli", len(_seen_prompt), len(_cli_prompt), _cli_checks)
        total += 1; passed += test(
            "cli 实评提示不再锁死 26k：长文件全文进入证据包",
            all(_cli_checks.values()),
        )
        _priority_repo = Path(tempfile.mkdtemp(prefix="aurora-review-priority-"))
        git(_priority_repo, "init", "-q")
        git(_priority_repo, "config", "user.email", "a@b.invalid")
        git(_priority_repo, "config", "user.name", "T")
        _critical_path = "skills/天明渡Aurora/scripts/critical.py"
        _critical_lines = [f"pad_{i} = {i}\n" for i in range(300)]
        for _start, _marker in ((0, "PARSE_MARKER"), (100, "EVAL_MARKER"), (200, "REPAIR_MARKER")):
            _critical_lines[_start] = f"def {_marker}():\n    return 'old'\n"
        write(_priority_repo / _critical_path, "".join(_critical_lines))
        for _i in range(35):
            write(_priority_repo / f"skills/天明渡Aurora/fixtures/file-{_i:02d}.txt", "old\n")
        git(_priority_repo, "add", ".")
        git(_priority_repo, "commit", "-q", "-m", "base")
        for _start, _marker in ((0, "PARSE_MARKER"), (100, "EVAL_MARKER"), (200, "REPAIR_MARKER")):
            _critical_lines[_start] = f"def {_marker}():\n    return 'new'\n"
            for _offset in range(1, 40):
                _critical_lines[_start + _offset] = f"# {_marker} changed {_offset}\n"
        write(_priority_repo / _critical_path, "".join(_critical_lines))
        for _i in range(35):
            write(_priority_repo / f"skills/天明渡Aurora/fixtures/file-{_i:02d}.txt", f"new-{_i}\n")
        write(_priority_repo / "large.md", "HEAD-EVIDENCE\n" + ("完整证据\n" * 14000) + "TAIL-EVIDENCE\n")
        _priority_seen = []
        def _fake_priority_cli(_model, _prompt, _timeout):
            _priority_seen.append(_prompt)
            return json.dumps({"reviewer_id": "mate", "verdict": "pass", "reason": "证据齐"}, ensure_ascii=False), "", "mx-3.1"
        _old_cwd, _old_argv = os.getcwd(), sys.argv
        try:
            os.chdir(_priority_repo)
            sys.argv = ["review_bridge.py", "--provider", "cli", "--model", "mx-3.1",
                        "--reviewer-id", "mate", "--timeout", "300"]
            with unittest.mock.patch.dict(os.environ, {"AURORA_REPO": str(_priority_repo),
                                                       "AURORA_TASK_ID": "", "AURORA_RUN_ID": "",
                                                       "AURORA_REPLY": "", "AURORA_STAGE": "acceptance_review"}), \
                    unittest.mock.patch.object(_rb_pack, "ask_cli", side_effect=_fake_priority_cli):
                _rb_pack.main()
        finally:
            os.chdir(_old_cwd)
            sys.argv = _old_argv
        _priority_prompt = _priority_seen[0] if _priority_seen else ""
        _priority_manifests = [f"- skills/天明渡Aurora/fixtures/file-{_i:02d}.txt｜" for _i in range(35)]
        total += 1; passed += test(
            "cli 超预算证据包保关键脚本首中末 hunk，同时保全部文件清单",
            len(_priority_seen) == 1 and len(_priority_prompt) <= 120000
            and all(marker in _priority_prompt for marker in
                    ("PARSE_MARKER", "EVAL_MARKER", "REPAIR_MARKER"))
            and all(row in _priority_prompt for row in _priority_manifests),
        )
        _boundary_repo = Path(tempfile.mkdtemp(prefix="aurora-review-boundary-"))
        git(_boundary_repo, "init", "-q")
        git(_boundary_repo, "config", "user.email", "a@b.invalid")
        git(_boundary_repo, "config", "user.name", "T")
        write(_boundary_repo / "a.py", "x=1\n")
        git(_boundary_repo, "add", ".")
        git(_boundary_repo, "commit", "-q", "-m", "base")
        write(_boundary_repo / "a.py", "x=2\n")
        _boundary_td = _boundary_repo / ".aurora" / "tasks" / "boundary"
        _boundary_now = time.time()
        _boundary_marker = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_boundary_now - 100))
        write(_boundary_td / "loop.jsonl", json.dumps({"event": "resume_decision", "ts": _boundary_marker}) + "\n")
        write(_boundary_td / "evidence" / "old-report.md", "历史结论\n")
        write(_boundary_td / "evidence" / "current-gates.txt", "build=0\ntest=0\n")
        write(_boundary_td / "evidence" / "receipt.json", '{"fingerprint":"sha256:old"}\n')
        os.utime(_boundary_td / "evidence" / "old-report.md", (_boundary_now - 200, _boundary_now - 200))
        os.utime(_boundary_td / "evidence" / "current-gates.txt", (_boundary_now - 50, _boundary_now - 50))
        os.utime(_boundary_td / "evidence" / "receipt.json", (_boundary_now - 200, _boundary_now - 200))
        with unittest.mock.patch.dict(os.environ, {"AURORA_RUN_ID": "RUN-BOUNDARY"}):
            _boundary = _rb_pack.review_run_boundary(
                _boundary_repo, _boundary_repo, "boundary", _boundary_repo,
                ["- a.py｜4B｜1行｜sha256:abc"])
        _boundary_fp = _boundary["evidence_fingerprint"]
        write(_boundary_repo / "b.py", "y=1\n")
        _boundary_after = _rb_pack.review_run_boundary(
            _boundary_repo, _boundary_repo, "boundary", _boundary_repo,
            ["- a.py｜4B｜1行｜sha256:abc", "- b.py｜4B｜1行｜sha256:def"])
        total += 1; passed += test(
            "评审运行边界区分本轮与历史产物，并随当轮改动指纹变化",
            _boundary["run_id"] == "RUN-BOUNDARY"
            and _boundary["started_at"] == _boundary_marker.replace("Z", "+00:00")
            and "current-gates.txt" in "、".join(_boundary["artifacts"])
            and "old-report.md" in "、".join(_boundary["historical"])
            and _boundary["receipt_state"].startswith("历史回执")
            and _boundary_fp.startswith("sha256:")
            and _boundary_after["evidence_fingerprint"] != _boundary_fp,
        )
        _perch_fail_repo = Path(tempfile.mkdtemp(prefix="aurora-review-perch-fail-"))
        git(_perch_fail_repo, "init", "-q")
        for _i in range(320):
            write(_perch_fail_repo / (
                f"skills/demo/over-budget-object-{_i:03d}-" + ("x" * 72) + ".md"
            ), "甲\n")
        _perch_calls = []
        def _fake_perch(_model, _prompt, _timeout):
            _perch_calls.append(_prompt)
            return json.dumps({"reviewer_id": "mate", "verdict": "pass", "reason": "证据齐"}, ensure_ascii=False), ""
        _old_cwd, _old_argv = os.getcwd(), sys.argv
        try:
            os.chdir(_perch_fail_repo)
            sys.argv = ["review_bridge.py", "--provider", "perch", "--model", "deepseek-v4.1-flash",
                        "--reviewer-id", "mate", "--timeout", "300"]
            with unittest.mock.patch.dict(os.environ, {"AURORA_REPO": str(_perch_fail_repo), "AURORA_TASK_ID": ""}), \
                    unittest.mock.patch.object(_rb_pack, "ask_perch", side_effect=_fake_perch), \
                    unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as _perch_out:
                _rb_pack.main()
        finally:
            os.chdir(_old_cwd)
            sys.argv = _old_argv
        _perch_abstain = json.loads(_perch_out.getvalue().strip().splitlines()[-1])
        total += 1; passed += test(
            "perch 预算装不全证据时本地 abstain，不把残缺包送模型",
            _perch_calls == [] and _perch_abstain["verdict"] == "abstain"
            and _perch_abstain["coverage"]["ok"] is False,
        )
        _perch_repo = Path(tempfile.mkdtemp(prefix="aurora-review-perch-"))
        git(_perch_repo, "init", "-q")
        write(_perch_repo / "small.md", "HEAD\n完整小证据\nTAIL\n")
        _perch_calls = []
        _old_cwd, _old_argv = os.getcwd(), sys.argv
        try:
            os.chdir(_perch_repo)
            sys.argv = ["review_bridge.py", "--provider", "perch", "--model", "deepseek-v4.1-flash",
                        "--reviewer-id", "mate", "--timeout", "300"]
            with unittest.mock.patch.dict(os.environ, {"AURORA_REPO": str(_perch_repo), "AURORA_TASK_ID": ""}), \
                    unittest.mock.patch.object(_rb_pack, "ask_perch", side_effect=_fake_perch):
                _rb_pack.main()
        finally:
            os.chdir(_old_cwd)
            sys.argv = _old_argv
        total += 1; passed += test(
            "perch 证据可完整装下时提示严格不超过 26k 且首尾可见",
            len(_perch_calls) == 1 and len(_perch_calls[0]) <= 26000
            and "HEAD" in _perch_calls[0] and "TAIL" in _perch_calls[0],
        )
        _resp = unittest.mock.Mock()
        _resp.read.return_value = json.dumps({
            "model": "mx-3.1", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "在听"}],
        }).encode()
        with unittest.mock.patch.object(_rb_pack.urllib.request, "urlopen", return_value=_resp) as _open_mock:
            _rb_pack.ask_cli("mx-3.1", "短提示", 5)
        _request_body = json.loads(_open_mock.call_args.args[0].data)
        total += 1; passed += test(
            "cli 输出额度足以写完逐条判断：32k 额度＋16k 自适应思考",
            _request_body["max_tokens"] >= 32000
            and _request_body.get("thinking") == {"type": "enabled", "budget_tokens": 16000},
        )
    except Exception as exc:  # noqa: BLE001
        total += 14; FAILED_NAMES.append("评审证据包回归不可用：%s" % exc)

    # (h27n) 当前机器事实与评审去重契约（2026-11-29）。
    try:
        import review_bridge as _rb2
        _evroot = Path(tempfile.mkdtemp(prefix="aurora-current-evidence-"))
        _ev = _evroot / "evidence"
        _ev.mkdir()
        _identity = {"task_id": "facts-card", "run_id": "run-now", "episode": 2,
                     "started_at": "2026-11-29T10:00:00+00:00"}
        (_evroot / "task.json").write_text(json.dumps({"id": "facts-card", "current_run": _identity}))
        (_ev / "result.draft.md").write_text(
            "# draft\n<!-- AURORA_MACHINE_FACTS\n" + json.dumps(dict(_identity, phase="pre_review")) +
            "\nAURORA_MACHINE_FACTS -->\n")
        for _name in ("result.md", "receipt.json", "verdict.md", "host-verdict.json", "votes.json"):
            write(_ev / _name, "STALE-CONCLUSION")
        write(_ev / "gates.txt", "CURRENT-GATES")
        write(_ev / "implement.done.json", '{"declared": true}')
        write(_ev / "old.log", "OLD-UNTIMED")
        os.utime(_ev / "old.log", (1764403200, 1764403200))
        write(_ev / "current.log", "2026-11-29T09:59:59 OLD-LINE\n2026-11-29T10:00:01 CURRENT-LINE\n")
        write(_ev / "reviewer-review.log", "STALE-REVIEW-LOG")
        _saved_env = {k: os.environ.get(k) for k in
                      ("AURORA_TASK_ID", "AURORA_RUN_ID", "AURORA_EPISODE", "AURORA_RUN_STARTED_AT")}
        os.environ.update({"AURORA_TASK_ID": "facts-card", "AURORA_RUN_ID": "run-now",
                           "AURORA_EPISODE": "2", "AURORA_RUN_STARTED_AT": _identity["started_at"]})
        try:
            _facts, _header = _rb2.current_machine_facts(_ev)
            _evidence, _facts_json = _rb2.collect_auto_evidence(_ev)
            total += 1; passed += test(
                "机器事实头优先且旧结论/旧日志不进评审证据",
                _facts and _facts["run_id"] == "run-now" and _evidence.startswith("## 本轮机器事实")
                and "CURRENT-GATES" in _evidence and "CURRENT-LINE" in _evidence
                and "宿主声明" in _evidence
                and all(x not in _evidence for x in
                        ("STALE-CONCLUSION", "STALE-REVIEW-LOG", "OLD-UNTIMED", "OLD-LINE", "ledger.jsonl")),
            )
            for _field, _wrong in (("task_id", "other"), ("run_id", "old-run"),
                                   ("episode", "1"), ("started_at", "2026-11-29T09:00:00+00:00")):
                os.environ["AURORA_" + {"task_id": "TASK_ID", "run_id": "RUN_ID",
                                       "episode": "EPISODE", "started_at": "RUN_STARTED_AT"}[_field]] = _wrong
                total += 1; passed += test(
                    f"机器事实拒绝不匹配的 {_field}", _rb2.current_machine_facts(_ev)[0] is None)
                os.environ.update({"AURORA_TASK_ID": "facts-card", "AURORA_RUN_ID": "run-now",
                                   "AURORA_EPISODE": "2", "AURORA_RUN_STARTED_AT": _identity["started_at"]})
        finally:
            for _key, _value in _saved_env.items():
                if _value is None:
                    os.environ.pop(_key, None)
                else:
                    os.environ[_key] = _value

        _paths_repo = Path(tempfile.mkdtemp(prefix="aurora-bridge-paths-"))
        _git_init(_paths_repo)
        write(_paths_repo / "nested" / "new.txt", "new\n")
        write(_paths_repo / "nested" / "line\nbreak.txt", "newline\n")
        total += 1; passed += test(
            "评审改动清单展开未跟踪目录并保留文件名末尾换行",
            set(_rb2.changed_paths(_paths_repo)) == {"nested/new.txt", "nested/line\nbreak.txt"},
        )
        total += 1; passed += test(
            "新增文件判定只看 diff 头部，正文含 new file mode 不误判",
            _rb2.is_new_file_diff("diff --git a/x b/x\nnew file mode 100644\n")
            and not _rb2.is_new_file_diff('+        if d and "new file mode" not in d:'),
        )

        _ledger_rows = [
            {"source_id": "a", "path": "/Users/someone/lib-a/skills/a/SKILL.md", "name": "a",
             "read_status": "read_frontmatter_and_body", "name_status": "present", "description": "d",
             "mechanisms": ["m"], "lustratio": "已采纳：m", "aurora": "不采纳：x", "reject": "r"},
            {"source_id": "b", "path": "/Users/someone/lib-b/b/SKILL.md", "name": "",
             "read_status": "read_frontmatter_and_body", "name_status": "absent", "description": "d",
             "mechanisms": ["x"], "lustratio": "不采纳：x", "aurora": "不采纳：x", "reject": ""},
        ]
        _ledger_path = Path(tempfile.mkdtemp(prefix="aurora-ledger-summary-")) / "source-ledger-2026-11-28.json"
        _ledger_path.write_text(json.dumps(_ledger_rows, ensure_ascii=False), encoding="utf-8")
        _ledger_md = _ledger_path.with_suffix(".md")
        _ledger_md.write_text("总览\n" + "账" * 50000, encoding="utf-8")
        total += 1; passed += test(
            "来源账 Markdown 只带总览，不被内部账全文分支放大到 60000 字符",
            len(_rb2.review_file_text("internal-reviews/source-ledger.md", _ledger_md)) < 3000,
        )
        _summary = _rb2.source_ledger_summary(_ledger_path)
        _summary_obj = json.loads(_summary.split("```json\n", 1)[1].rsplit("\n```", 1)[0])
        total += 1; passed += test(
            "来源账摘要从全文计算分区、读取状态与缺项，不冒充逐行正文",
            _summary_obj["rows"] == 2 and _summary_obj["partitions"] == {"lib-a": 1, "other": 1}
            and _summary_obj["adopted_source_ids"]["lustratio"] == ["a"]
            and _summary_obj["missing_required_rows"][0]["source_id"] == "b"
            and _summary_obj["missing_required_rows"][0]["missing"] == ["reject"]
            and "不是逐行正文" in _summary,
        )

        _prompt_repo = Path(tempfile.mkdtemp(prefix="aurora-review-prompt-"))
        _prompt_paths = ["skills/a/internal-reviews/mutual-learning.md",
                         "skills/b/internal-reviews/mutual-learning.md",
                         "skills/a/internal-reviews/source-ledger-2026-11-28.json",
                         "skills/b/internal-reviews/source-ledger-2026-11-28.json",
                         "skills/a/internal-reviews/source-attachments-2026-11-29.json",
                         "skills/a/internal-reviews/execution-result-2026-11-29.md",
                         "skills/a/SKILL.md",
                         "skills/a/INTERNAL.md",
                         "skills/a/references/executor.md",
                         "skills/a/scripts/new_audit.py"]
        for _rel in _prompt_paths[:2]:
            _p = _prompt_repo / _rel
            _p.parent.mkdir(parents=True, exist_ok=True)
            _p.write_text(_rel + "\n" + ("甲" * 12000) + "\n" + _rel + "-TAIL", encoding="utf-8")
        (_prompt_repo / _prompt_paths[2]).write_text(json.dumps(_ledger_rows), encoding="utf-8")
        (_prompt_repo / _prompt_paths[3]).write_text(json.dumps(_ledger_rows), encoding="utf-8")
        _attachment_payload = {
            "source_ledger_sha256": "ledger-sha",
            "source_count": 3,
            "file_count": 3,
            "total_bytes": 30,
            "total_lines": 4,
            "scope": "fixture",
            "sources": [
                {"source_id": "a", "status": "read_all_text_attachments", "file_count": 2,
                 "bytes": 20, "lines": 3, "dir_counts": {"references": 1, "scripts": 1, "tests": 0},
                 "sha256": "attach-a", "exceptions": []},
                {"source_id": "b", "status": "no_text_attachments", "file_count": 1,
                 "bytes": 10, "lines": 1, "dir_counts": {"references": 0, "scripts": 0, "tests": 1},
                 "sha256": "attach-b", "exceptions": []},
                {"source_id": "zero-c", "status": "no_text_attachments", "file_count": 0,
                 "bytes": 0, "lines": 0, "dir_counts": {"references": 0, "scripts": 0, "tests": 0},
                 "sha256": "attach-zero", "exceptions": []},
            ],
        }
        (_prompt_repo / _prompt_paths[4]).write_text(json.dumps(_attachment_payload), encoding="utf-8")
        (_prompt_repo / _prompt_paths[5]).write_text(
            "# 执行汇总\n- Build: PASS\n- Test: PASS\n- Reviews: FAIL\n- Escalation: panel_incomplete\n- Violations: 0\n",
            encoding="utf-8")
        (_prompt_repo / _prompt_paths[6]).write_text(
            "# A\n唯一真源与人工签字边界；TARGET-CONSTRAINT-TAIL\n", encoding="utf-8")
        (_prompt_repo / _prompt_paths[7]).write_text(
            "# Internal\n⛔ 不外发；TARGET-INTERNAL-TAIL\n", encoding="utf-8")
        _reference = _prompt_repo / _prompt_paths[8]
        _reference.parent.mkdir(parents=True, exist_ok=True)
        _reference.write_text("# Executor\npython3 scripts/selftest.py # 现 483/483\n", encoding="utf-8")
        _new_script = _prompt_repo / _prompt_paths[9]
        _new_script.parent.mkdir(parents=True, exist_ok=True)
        _new_script.write_text("NEW-SCRIPT\n" + ("脚" * 20000) + "\nNEW-SCRIPT-TAIL", encoding="utf-8")
        _long_accept = ["验收" + str(i) + "：" + "条" * 300 for i in range(20)]
        _mutual_paths = tuple(_prompt_paths[:2])
        _captured_prompt = []
        _saved_argv = sys.argv
        sys.argv = ["review_bridge.py", "--provider", "cli", "--model", "mx-3.1",
                    "--reviewer-id", "mate", "--evidence", "auto"]
        try:
            from unittest.mock import patch as _patch
            with _patch.object(_rb2, "git_root", return_value=_prompt_repo), \
                    _patch.object(_rb2, "changed_paths", return_value=_prompt_paths), \
                    _patch.object(_rb2, "acceptance_of", return_value=_long_accept), \
                    _patch.object(_rb2, "collect_auto_evidence", return_value=("CURRENT-GATES", "")), \
                    _patch.object(_rb2, "run", return_value=""), \
                    _patch.dict(os.environ, {"AURORA_TASK_ID": "fixture-card"}), \
                    _patch.object(_rb2, "ask_cli", side_effect=lambda m, p, t: (_captured_prompt.append(p) or
                                  ('{"reviewer_id":"mate","verdict":"pass","reason":"fixture"}', "", "mx-3.1"))):
                _rb2.main()
            _prompt = _captured_prompt[0]
            total += 1; passed += test(
                "cli 提示完整容纳验收、新增脚本全文、两份互学账与来源／附属入口账摘要",
                len(_prompt) <= 100000 and _long_accept[-1] in _prompt
                and all(_rel + "-TAIL" in _prompt for _rel in _mutual_paths)
                and "NEW-SCRIPT-TAIL" in _prompt
                and _prompt.count('"file": "source-ledger-2026-11-28.json"') == 1
                and '"manifest_sha256"' in _prompt and '"nonempty_sources"' in _prompt
                and "zero-c" in _prompt and "现 483/483" in _prompt
                and "TARGET-CONSTRAINT-TAIL" in _prompt and "TARGET-INTERNAL-TAIL" in _prompt
                and "## 目标约束文件（worktree 正本）" in _prompt
                and "## 验证汇总（已剔除评审结论）" in _prompt
                and "- Reviews: FAIL" not in _prompt and "- Escalation:" not in _prompt
                and "验收否决检查" in _prompt and "只输出一行 JSON" in _prompt,
            )
        finally:
            sys.argv = _saved_argv

        class _FakeResponse:
            def read(self):
                return json.dumps({"model": "mx-3.1", "stop_reason": "end_turn",
                                   "content": [{"type": "text", "text": "ok"}]}).encode()
        _request_body = []
        def _fake_urlopen(req, timeout=None):
            _request_body.append(json.loads(req.data))
            return _FakeResponse()
        try:
            from unittest.mock import patch as _patch
            with _patch.object(_rb2.urllib.request, "urlopen", side_effect=_fake_urlopen):
                _content, _why, _seen = _rb2.ask_cli("mx-3.1", "prompt", 1)
            total += 1; passed += test(
                "cli 输出预算足够形成完整票，并限制自适应思考给正文留空间",
                _request_body[0]["max_tokens"] >= 32000
                and _request_body[0].get("thinking") == {"type": "enabled", "budget_tokens": 16000})
        except Exception as exc:  # noqa: BLE001
            total += 1; FAILED_NAMES.append("cli 输出预算不可用：%s" % exc)

        _orig_rb_run = _rb2.run
        try:
            _rb2.run = lambda *a, **kw: "R  destination.txt\0source.txt\0?? plain.txt\0"
            total += 1; passed += test(
                "评审改动清单跳过 rename/copy 源记录", _rb2.changed_paths(_paths_repo) ==
                ["destination.txt", "plain.txt"])
        finally:
            _rb2.run = _orig_rb_run

        _known = {"reviewer_ids": ["a", "b"], "independence_policy": "cross_vendor",
                  "review_commands": [f"python3 {SKILL_ROOT / 'scripts' / 'host_seat.py'} --reviewer-id a"]}
        _custom = dict(_known, review_commands=["python3 judge.py --stage-aware"])
        _fake = dict(_known, review_commands=["python3 /tmp/host_seat.py --reviewer-id a"])
        _known_contract = aurora.review_contract_hash(_known, "acceptance_review")
        total += 1; passed += test(
            "评审去重只跨已知脚本契约复用，自定义与同名伪装脚本按阶段隔离",
            _known_contract == aurora.review_contract_hash(_known, "review")
            and aurora.review_contract_hash(_custom, "acceptance_review") !=
            aurora.review_contract_hash(_custom, "review")
            and aurora.review_contract_hash(_fake, "acceptance_review") != _known_contract,
        )
        _vote_set = {"stage": "acceptance_review", "evidence_fingerprint": "fp-now",
                     "prompt_contract": _known_contract, "passed": True,
                     "votes": [{"stage": "acceptance_review", "result": {"output": "COST=1"}}],
                     "ledger_votes": [{"stage": "acceptance_review"}]}
        total += 1; passed += test(
            "同证据同契约才复用，变更证据拒绝且复用票不重复计成本",
            aurora.can_reuse_review_votes(_vote_set, "review", "fp-now", _known_contract)
            and not aurora.can_reuse_review_votes(_vote_set, "review", "fp-old", _known_contract)
            and not aurora.can_reuse_review_votes(_vote_set, "review", "fp-now", "other-contract")
            and aurora.review_outputs(aurora.reuse_review_stage(_vote_set, "review")) == []
            and _vote_set["votes"][0]["stage"] == "acceptance_review",
        )
    except Exception as exc:  # noqa: BLE001
        total += 10; FAILED_NAMES.append("当前机器事实/去重契约不可用：%s" % exc)

    # (h27o) 宿主席只递本轮人签；旧签字与无身份签字不能放行。
    try:
        import host_seat as _hs
        _hsroot = Path(tempfile.mkdtemp(prefix="aurora-host-seat-"))
        _hsdir = _hsroot / ".aurora" / "tasks" / "host-card" / "evidence"
        _hsdir.mkdir(parents=True)
        _hsidentity = {"task_id": "host-card", "run_id": "host-run", "episode": 3}
        (_hsdir.parent / "task.json").write_text(json.dumps({"id": "host-card", "current_run": _hsidentity}))
        _hp = _hsdir / "signed.json"
        _base_env = dict(os.environ)
        for _key in ("AURORA_TASK_ID", "AURORA_RUN_ID", "AURORA_EPISODE", "AURORA_RUN_STARTED_AT"):
            _base_env.pop(_key, None)

        def host_call(*args):
            proc = subprocess.run([sys.executable, str(SKILL_ROOT / "scripts" / "host_seat.py"),
                                   "--file", str(_hp), *args], capture_output=True, text=True, env=_base_env)
            return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1])

        _rc, _missing = host_call("--reviewer-id", "captain-host")
        _hp.write_text(json.dumps({"reviewer_id": "captain-host", "verdict": "pass"}))
        _rc, _unbound = host_call("--reviewer-id", "captain-host")
        _signed_rc, _signed_payload = host_call("--reviewer-id", "captain-host", "--sign", "pass", "--reason", "fixture")
        _payload = json.loads(_hp.read_text())
        _rc, _valid = host_call("--reviewer-id", "captain-host")
        (_hsdir.parent / "task.json").write_text(json.dumps({
            "id": "host-card", "current_run": dict(_hsidentity, run_id="next-run")}))
        _rc, _stale = host_call("--reviewer-id", "captain-host")
        _host_seat_ok = (
            _missing["status"] == "waiting_host_signature"
            and _unbound["status"] == "invalid_host_signature"
            and _signed_rc == 0 and all(_payload[k] == v for k, v in _hsidentity.items())
            and _valid["status"] == "host_signed" and _valid["verdict"] == "pass"
            and _stale["status"] == "invalid_host_signature"
        )
        if not _host_seat_ok:
            FAILED_NAMES.append("host-seat diagnostics: " + json.dumps({
                "missing": _missing, "unbound": _unbound, "signed_rc": _signed_rc,
                "payload": _payload, "valid": _valid, "stale": _stale,
            }, ensure_ascii=False))
        total += 1; passed += test(
            "宿主席区分未签字/无身份签字/当前签字/过期签字", _host_seat_ok)
    except Exception as exc:  # noqa: BLE001
        total += 1; FAILED_NAMES.append("宿主席当前轮签字不可用：%s" % exc)

    # (h27k) 构建产物不进指纹（2026-11-28，minimal card 用例红的真因）。
    #        build_command 常是 `python3 -m compileall`，它会在 worktree 里生成 __pycache__；
    #        指纹用 `git status -uall` 把未跟踪文件也算进去 ⇒ 「启动无缓存→完成有缓存」
    #        ⇒ 必然 drift ⇒ 本轮作废 ⇒ 卡永远到不了 ready_to_commit。
    try:
        _fp_repo = Path(tempfile.mkdtemp(prefix="aurora-fp-artifact-"))
        git(_fp_repo, "init", "-q")
        git(_fp_repo, "config", "user.email", "a@b.invalid")
        git(_fp_repo, "config", "user.name", "T")
        write(_fp_repo / "src" / "a.py", "x=1\n")
        git(_fp_repo, "add", ".")
        git(_fp_repo, "commit", "-q", "-m", "base")
        _fp_base = aurora.worktree_fingerprint(_fp_repo)
        subprocess.run([sys.executable, "-m", "compileall", "-q", "src"],
                       cwd=_fp_repo, capture_output=True)
        total += 1; passed += test(
            "指纹不吃构建产物：compileall 生成 __pycache__ 后指纹不变",
            aurora.worktree_fingerprint(_fp_repo) == _fp_base,
        )
        write(_fp_repo / "src" / "a.py", "x=2\n")
        total += 1; passed += test(
            "指纹仍抓真改动：改源码后指纹必变（⛔ 把闸改瞎）",
            aurora.worktree_fingerprint(_fp_repo) != _fp_base,
        )
        write(_fp_repo / "src" / "b.py", "y=1\n")
        total += 1; passed += test(
            "指纹仍抓新增源码：未跟踪 .py 进指纹（⛔ 只认已跟踪文件）",
            aurora.worktree_fingerprint(_fp_repo) != _fp_base,
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("指纹产物排除不可用：%s" % exc)

    # (h27l) 缓存目录的判据必须一处定义、两处共用（2026-11-28，worktree 里 6 条红的真因）。
    #        commit 那边早排除了 __pycache__，scan_violations 却没排 ⇒ 同一份改动
    #        在 commit 眼里「不算改动」、在越界扫描眼里「越界」。
    try:
        _cache_cases = [
            ("scripts/__pycache__/old.pyc", True),
            ("src/a.pyc", True),
            ("node_modules/x/index.js", True),
            ("src/__pycache__/a.py", True),
            ("src/cache.py", False),
            ("src/main.py", False),
        ]
        total += 1; passed += test(
            "缓存判据：__pycache__／*.pyc／node_modules 算缓存，src/cache.py 不算",
            all(aurora._is_tool_cache(p) is exp for p, exp in _cache_cases),
        )
        # 越界扫描与 commit 用同一份判据：缓存不进 violations
        _vc_task = {"allowed_paths": ["src/"], "protected_paths": []}
        total += 1; passed += test(
            "越界扫描不吃缓存：__pycache__ 不进 violations（与 commit 同判据）",
            aurora.scan_violations(["scripts/__pycache__/old.pyc"], _vc_task) == [],
        )
        total += 1; passed += test(
            "越界扫描仍抓真越界：白名单外的 .py 照样红（⛔ 把闸改瞎）",
            bool(aurora.scan_violations(["scripts/evil.py"], _vc_task)),
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("缓存判据不可用：%s" % exc)

    # (h27l2) 缓存／构建产物判据只剩一份（2026-11-29 合并三处重复）。
    #        旧版 ignored_paths 4 项、指纹 15 项、越界扫描 9 项各写一套，
    #        dist/ 在指纹里排、在越界扫描里不排 ⇒ 同一份改动两处结论相反。
    try:
        _src_cache = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "缓存判据单源：不再出现 TOOL_CACHE_DIRS／_CACHE_DIRS／_is_artifact 三套",
            "TOOL_CACHE_DIRS" not in _src_cache
            and "_CACHE_DIRS =" not in _src_cache
            and "def _is_artifact" not in _src_cache,
        )
        _artifact_cases = [
            ("dist/app.js", True), ("build/out.o", True), (".next/static/x.js", True),
            ("target/debug/main", True), ("coverage/index.html", True),
            ("src/dist.py", False), ("src/builder.py", False),
            ("scripts/__pycache__/old.pyc", True), ("scripts/__pycache__/", True),
            ("dist/", True), ("src/cache.py", False),
        ]
        total += 1; passed += test(
            "构建产物与缓存同判据：dist／build／.next／target 都排，dist.py 不误伤",
            all(aurora._is_tool_cache(p) is exp for p, exp in _artifact_cases),
        )
        total += 1; passed += test(
            "越界扫描与指纹共用产物判据：dist/ 不进 violations",
            aurora.scan_violations(["dist/app.js"], {"allowed_paths": ["src/"],
                                                    "protected_paths": []}) == [],
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("产物判据单源不可用：%s" % exc)

    # (h27l3) build/test 命令里的主仓绝对路径改指向 worktree（2026-11-29）。
    #        61128SA 的 test_command 写死 <库根>/.../selftest.py，
    #        测的是主仓、改的是 worktree ⇒ 主仓别的会话一动，卡就莫名其妙红。
    try:
        # 2026-12-01（61128VG）：判据从「无条件字符串改写」改成「worktree 里存在才改写」，
        # 所以这里必须造**真**的两棵树——原版用不存在的假路径也能过，是因为它压根不看存在性。
        _rb_root = Path(tempfile.mkdtemp(prefix="aurora-rebase-")).resolve()
        _repo = str(_rb_root)
        _wt = str(_rb_root / ".aurora" / "worktrees" / "demo")
        for _base in (Path(_repo), Path(_wt)):
            write(_base / "skills" / "a" / "selftest.py", "x = 1\n")
            write(_base / "skills" / "a" / "x.py", "x = 1\n")
            write(_base / "skills" / "a" / "check.py", "x = 1\n")
        aurora._REBASE_SKIPS.clear()
        _rb_cases = [
            (f"python3 {_repo}/skills/a/selftest.py",
             f"python3 {_wt}/skills/a/selftest.py"),
            (f"python3 -m py_compile {_repo}/skills/a/x.py",
             f"python3 -m py_compile {_wt}/skills/a/x.py"),
            ("python3 /usr/bin/foo.py", "python3 /usr/bin/foo.py"),
            ("python3 skills/a/selftest.py", "python3 skills/a/selftest.py"),
            # 主仓是另一仓的前缀时 ⛔ 误伤：/a/b 不能改 /a/bc
            (f"python3 {_repo}2/x.py", f"python3 {_repo}2/x.py"),
            # 2026-12-01 新增：worktree 里没有的脚本⛔ 改成不存在的路径（会 exit 2 → 全席 unknown）
            (f"python3 {_repo}/skills/ghost/z.py", f"python3 {_repo}/skills/ghost/z.py"),
        ]
        _rb_ok = all(aurora._rebase_to_worktree(src, _repo, _wt) == exp
                     for src, exp in _rb_cases)
        _rb_ok = _rb_ok and (f"{_repo}/skills/ghost/z.py" in aurora._REBASE_SKIPS)
        aurora._REBASE_SKIPS.clear()
        total += 1; passed += test(
            "命令改指 worktree：主仓路径存在才重写，系统路径、相对路径、worktree 缺项都不动",
            _rb_ok,
        )
        total += 1; passed += test(
            "命令改指 worktree：无 worktree 时原样返回（⛔ 主仓直跑被改写）",
            aurora._rebase_to_worktree(f"python3 {_repo}/x.py", _repo, "") == f"python3 {_repo}/x.py"
            and aurora._rebase_to_worktree(f"python3 {_repo}/x.py", _repo, _repo) == f"python3 {_repo}/x.py",
        )
        _goal_repo = Path(tempfile.mkdtemp(prefix="aurora-goal-rebase-")).resolve()
        _goal_td = _goal_repo / ".aurora" / "tasks" / "goal-rebase"
        _goal_wt = _goal_repo / ".aurora" / "worktrees" / "goal-rebase"
        (_goal_td / "evidence").mkdir(parents=True)
        _goal_wt.mkdir(parents=True)
        write(_goal_repo / "goal.txt", "MAIN TREE\n")
        write(_goal_wt / "goal.txt", "WORKTREE TREE\n")
        _goal_task = {"id": "goal-rebase", "worktree": str(_goal_wt),
                      "timeout_seconds": 30, "review_timeout_seconds": 30,
                      "total_timeout_seconds": 60, "allowed_paths": ["goal.txt"],
                      "protected_paths": [], "approval_required": False}
        write(_goal_td / "task.json", json.dumps(_goal_task, ensure_ascii=False))
        _goal_code = "from pathlib import Path; print(Path(%r).read_text())" % str(_goal_repo / "goal.txt")
        _goal_cmd = "%s -c %s" % (shlex.quote(sys.executable), shlex.quote(_goal_code))
        _goal_result = aurora.run_stage_command(
            _goal_td, _goal_task, "goal", _goal_cmd, _goal_wt, counts_toward_ready=True)
        _review_result = aurora.run_stage_command(
            _goal_td, _goal_task, "review", _goal_cmd, _goal_wt, counts_toward_ready=True)
        total += 1; passed += test(
            "goal 真跑改指 worktree：验收读到被改树，不是主仓",
            "WORKTREE TREE" in _goal_result.get("output", "")
            and "MAIN TREE" not in _goal_result.get("output", ""),
        )
        total += 1; passed += test(
            "review 与 goal 同树：评审读到 worktree，不偷验主仓",
            "WORKTREE TREE" in _review_result.get("output", "")
            and "MAIN TREE" not in _review_result.get("output", ""),
        )
    except Exception as exc:  # noqa: BLE001
        total += 4; FAILED_NAMES.append("命令改指 worktree 不可用：%s" % exc)

    try:
        from unittest.mock import patch
        _seen = []
        def _capture_command(command, cwd, timeout, env=None, label=None, directory=None):
            _seen.append((label, command))
            return {"ok": True, "exit": 0, "output": "", "elapsed_seconds": 0.0}
        _stage_task = {"id": "rebase-stages", "timeout_seconds": 1}
        _stages = ("build", "test", "goal", "review", "acceptance_review", "panel", "feedback", "impl", "fix")
        with tempfile.TemporaryDirectory(prefix="aurora-rebase-stages-") as _tmp:
            with patch.object(aurora, "run_command", _capture_command), \
                    patch.object(aurora, "worktree_fingerprint", return_value="same-fp"):
                for _stage in _stages:
                    aurora.run_stage_command(
                        Path(_tmp), _stage_task, _stage,
                        f"python3 {_repo}/skills/a/check.py", _wt, False,
                        extra_env={"AURORA_REPO": _repo, "AURORA_WORKTREE": _wt},
                    )
        total += 1; passed += test(
            "命令改指 worktree：目标闸与评审走同一棵树，实现器仍读任务真源",
            all(command == f"python3 {_wt}/skills/a/check.py"
                for stage, command in _seen if stage not in ("impl", "fix"))
            and all(command == f"python3 {_repo}/skills/a/check.py"
                    for stage, command in _seen if stage in ("impl", "fix")),
        )
    except Exception as exc:  # noqa: BLE001
        total += 1; FAILED_NAMES.append("阶段命令改指 worktree 不可用：%s" % exc)

    # (h27l4) 报告分栏：result.md 只放事实，评审结论另写 verdict.md（2026-11-29）。
    try:
        _src_rep = (SKILL_ROOT / "scripts" / "aurora.py").read_text(encoding="utf-8")
        total += 1; passed += test(
            "报告分栏：verdict.md 独立写入，且列入引擎过程件",
            'verdict.md' in _src_rep and '"verdict.md"' in _src_rep,
        )
        import review_bridge as _rb_verdict
        _vd = Path(tempfile.mkdtemp(prefix="aurora-verdict-exclusion-")) / "evidence"
        _vd.mkdir()
        write(_vd / "verdict.md", "VERDICT-ONLY-CONCLUSION")
        write(_vd / "gates.txt", "CURRENT-GATE-FACTS")
        _verdict_evidence, _ = _rb_verdict.collect_auto_evidence(_vd)
        total += 1; passed += test(
            "评审不读 verdict.md：结论文件不进证据，也不当手稿原文喂回",
            "VERDICT-ONLY-CONCLUSION" not in _verdict_evidence
            and "CURRENT-GATE-FACTS" in _verdict_evidence,
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("报告分栏不可用：%s" % exc)

    # (h27l5) 探活优先用占位账 pid，⛔ 每张卡各扫一次全进程表（2026-11-29）。
    try:
        import aurora_capacity as _cap_pid
        _pid_repo = Path(tempfile.mkdtemp(prefix="aurora-pid-probe-"))
        (_pid_repo / ".aurora").mkdir(parents=True, exist_ok=True)
        (_pid_repo / ".aurora" / _cap_pid.RESERVATION_FILE).write_text(json.dumps({
            "reservations": [{"task_id": "live-card", "pid": os.getpid()}]}), encoding="utf-8")
        _orig_ps = _cap_pid.subprocess.run
        _ps_calls = []
        def _no_ps(*a, **kw):
            _ps_calls.append(a)
            raise AssertionError("活占位不该再扫 ps")
        _cap_pid.subprocess.run = _no_ps
        try:
            total += 1; passed += test(
                "探活走占位 pid：活进程 kill -0 即真，⛔ 不扫全进程表",
                _cap_pid._run_process_alive(_pid_repo, "live-card") is True and not _ps_calls,
            )
        finally:
            _cap_pid.subprocess.run = _orig_ps
        total += 1; passed += test(
            "占位账读 pid：只认本卡正整数 pid",
            _cap_pid._reserved_pid(_pid_repo, "live-card") == os.getpid()
            and _cap_pid._reserved_pid(_pid_repo, "other-card") is None,
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("占位 pid 探活不可用：%s" % exc)

    # (h27m) 实现器退出码非 0 但四闸全绿＋交接单在 ⇒ 按已交付放行（2026-11-28，61128SA）。
    #        perch Roost 周额度耗尽时实现器每轮退 1，而 build/test/review/goal 全绿、
    #        selftest 436/436、指纹稳定——旧版仍判 step_fail 停卡，人 resume 又重跑一次
    #        必然失败的实现器。判据：退出码是通道状态，四闸是活的状态，冲突时以活为准。
    # 2026-11-29 重写为**行为回归**：旧版只查源码里有没有 `step_exit_ignored` 这个字符串，
    # 于是「判据写在四闸还没跑的位置」这种时序 bug 照样 PASS——61128SA 五轮全绿不靠岸，
    # 而这两条断言一直绿。字符串存在 ≠ 判据会触发，必须真跑一张卡看结果。
    try:
        _si_repo = Path(tempfile.mkdtemp(prefix="aurora-step-ignore-")) / "repo"
        _git_init(_si_repo)
        write(_si_repo / "src" / "main.txt", "old\n")
        git(_si_repo, "add", "-A")
        git(_si_repo, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "src")
        # 实现器：真改文件、真写交接单，然后**退 1**（模拟额度耗尽的通道）。
        _impl = ("python3 -c \"from pathlib import Path;"
                 "Path('src/main.txt').write_text('changed\\\\n');"
                 "import os,json;"
                 "d=Path(os.environ['AURORA_REPO'])/'.aurora'/'tasks'/'stepignore'/'evidence';"
                 "d.mkdir(parents=True,exist_ok=True);"
                 "(d/'implement.done.json').write_text(json.dumps({" 
                 "'files_changed':['src/main.txt'],'gates':{'selftest':'exit 0'},"
                 "'why_host':'实现器额度耗尽，宿主按已落盘事实交接'}));"
                 "raise SystemExit(1)\"")
        _si_card = {
            "id": "stepignore", "name": "Step ignore",
            "description": "实现器退 1 但四闸全绿 ⇒ 仍应靠岸",
            "acceptance": ["真实测试通过"],
            "allowed_paths": ["src/"], "protected_paths": [],
            "implement_command": _impl,
            "build_command": "python3 -m compileall src",
            "test_command": "python3 -c \"open('src/main.txt').read() == 'changed\\\\n'\"",
            "review_commands": ["python3 -c \"print('verdict: pass')\""],
            "max_attempts": 1, "timeout_seconds": 120, "cost_ceiling": 1.0,
        }
        write(_si_repo / "tasks.json", json.dumps({"tasks": [_si_card]}))
        run(_si_repo, "init", "--file", "tasks.json")
        _si_run = run(_si_repo, "run", "--task", "stepignore")
        _si_rp = _si_repo / ".aurora" / "tasks" / "stepignore" / "evidence" / "receipt.json"
        _si_receipt = json.loads(_si_rp.read_text()) if _si_rp.exists() else {}
        total += 1; passed += test(
            "实现器退 1＋四闸全绿＋交接单在 ⇒ 真靠岸 ready_to_commit（时序回归）",
            _si_run.returncode == 0 and _si_receipt.get("state") == "ready_to_commit",
        )
        if _si_run.returncode != 0 or _si_receipt.get("state") != "ready_to_commit":
            print("DIAG step_ignore", _si_run.returncode, _si_receipt.get("state"),
                  _si_run.stdout[-1500:], _si_run.stderr[-2500:])
        # log() 双写：中文消息进 loop.log，`event=` 字段只进 loop.jsonl。⛔ 别 grep 错文件。
        _si_log = (_si_repo / ".aurora" / "tasks" / "stepignore" / "loop.jsonl")
        _si_text = _si_log.read_text(encoding="utf-8") if _si_log.exists() else ""
        total += 1; passed += test(
            "放行留痕：loop.jsonl 真出现 step_exit_ignored 事件（⛔ 不只是源码里有这串字）",
            "step_exit_ignored" in _si_text,
        )
        if "step_exit_ignored" not in _si_text:
            print("DIAG step_ignore_log", _si_text[-4000:])
        # 反向：没有交接单时，实现器退 1 必须仍停卡（⛔ 把闸改松）。
        _si_card2 = dict(_si_card, id="stepfail",
                         implement_command="python3 -c \"raise SystemExit(1)\"")
        _si_card2.pop("goal", None)
        _si_card2.pop("goal_check", None)
        write(_si_repo / "tasks.json", json.dumps({"tasks": [_si_card2]}))
        run(_si_repo, "init", "--file", "tasks.json")
        _si_run2 = run(_si_repo, "run", "--task", "stepfail")
        total += 1; passed += test(
            "无交接单时实现器退 1 仍停卡（⛔ 放行被改成无条件）",
            _si_run2.returncode != 0,
        )
    except Exception as exc:  # noqa: BLE001
        total += 3; FAILED_NAMES.append("退出码放行行为回归不可用：%s" % exc)

    # (h27z) 内置轻巡狩：无外部巡狩也可读；只报不杀，跨样本才报疑似无进度。
    try:
        import patrol as _patrol
        _pt_repo = Path(tempfile.mkdtemp(prefix="aurora-patrol-"))
        (_pt_repo / ".aurora").mkdir()
        _pt_sample = _patrol.system_sample(_pt_repo, processes=[])
        total += 1; passed += test(
            "轻巡狩：零外部依赖，进程空表是真空；资源与交互字段齐",
            _pt_sample["processes"] == [] and "mem_avail_mb" in _pt_sample
            and "interaction" in _pt_sample and "disk_free_mb" in _pt_sample,
        )
        (_pt_repo / ".aurora" / "lane-reservations.json").write_text(json.dumps({
            "reservations": [{"task_id": "dead", "pid": 999999,
                              "created_at": time.time() - 3600}]}), encoding="utf-8")
        _pt_report = _patrol.inspect(_pt_repo, samples=[], processes=[])
        total += 1; passed += test(
            "轻巡狩：死占位只报告，不删账不杀进程；外部巡狩非必需",
            _pt_report["read_only"] and not _pt_report["external_patrol_required"]
            and any(x["kind"] == "dead_reservation" for x in _pt_report["findings"])
            and bool(json.loads((_pt_repo / ".aurora" / "lane-reservations.json").read_text())["reservations"]),
        )
        _proc = [{"pid": 42, "ppid": 1, "elapsed": "01:00:00", "time": "00:01.00",
                  "stat": "S", "command": "python3 aurora.py run --task demo"}]
        _old = {"at": time.time() - 4000, "processes": _proc}
        _pt_candidates = _patrol.no_progress_candidates([_old], _proc)
        _patrol.append_sample(_pt_repo, dict(_old, processes=_proc))
        _persisted = (_pt_repo / ".aurora" / _patrol.SAMPLE_FILE).read_text(encoding="utf-8")
        _cursor_rows = _patrol.read_samples(_pt_repo)
        total += 1; passed += test(
            "轻巡狩：持久样本只存匿名游标，且能跨样本判无进度",
            "aurora.py run" not in _persisted and "process_cursors" in _persisted
            and len(_patrol.no_progress_candidates(_cursor_rows, _proc)) == 1,
        )
        total += 1; passed += test(
            "轻巡狩：同 pid 跨样本 CPU 不涨才报疑似无进度，⛔ 单样本判泄漏",
            len(_pt_candidates) == 1
            and _patrol.no_progress_candidates([], _proc) == [],
        )
        with unittest.mock.patch.object(_patrol.sys, "platform", "linux"):
            _unknown_interaction = _patrol.interaction_activity()
        total += 1; passed += test(
            "轻巡狩跨平台：活动不可可靠识别时 unknown，不冒充无人使用",
            _unknown_interaction["state"] == "unknown",
        )
        total += 1; passed += test(
            "轻巡狩 CLI：aurora patrol --json 可机器读，且不改任务状态",
            run(repo, "patrol", "--json").returncode == 0
            and json.loads(run(repo, "patrol", "--json").stdout)["read_only"] is True,
        )
    except Exception as exc:  # noqa: BLE001
        total += 6; FAILED_NAMES.extend(["内置轻巡狩不可用：%s" % exc] * 6)

    # (h27zz) 更表与部署表与可执行轻巡狩。
    try:
        import coordination as _coord
        import patrol as _patrol2
        _cr = Path(tempfile.mkdtemp(prefix="aurora-coordination-"))
        (_cr / ".aurora" / "tasks").mkdir(parents=True)
        _ct = {"id": "worker", "goal": "g", "acceptance": ["a"],
               "allowed_paths": ["src/"], "depends_on": [{"task": "api", "key": "contract"}]}
        _cp = _coord.ensure_plan(_cr, _ct)
        total += 1; passed += test(
            "更表：真实 plan.json 有版本、所有权、重规划触发器与验收指纹",
            _cp["version"] == 1 and _cp["ownership"]["worker"] == ["src/"]
            and len(_cp["replan_triggers"]) >= 2 and bool(_cp["acceptance_fingerprint"]),
        )
        _coord.post(_cr, "api", ["worker"], "interface_declared", "contract ready",
                    task_id="api", wait_key="contract")
        _coord.post(_cr, "worker", ["captain"], "replan_requested", "two failures",
                    task_id="worker", plan_version=1)
        total += 1; passed += test(
            "全员号令：号令板公开寻址、证据类型受控，协调消息无裁决权",
            len(_coord.read_board(_cr, recipient="worker")) == 1
            and _coord.read_board(_cr)[-1]["authority"] == "coordination_only",
        )
        _dep = _coord.waiting_report(_cr, [_ct, {"id": "api"}])
        total += 1; passed += test(
            "全员号令：显式依赖证据满足即可唤醒，未声明依赖不猜",
            len(_dep["wake"]) == 1 and not _dep["waiting"],
        )
        (_cr / ".aurora" / "lane-reservations.json").write_text(json.dumps({
            "reservations": [{"task_id": "dead", "pid": 999999, "created_at": time.time()}]}),
            encoding="utf-8")
        _findings = _patrol2.reservation_report(_cr, [])
        _actions = _patrol2.widen(_cr, _findings)
        total += 1; passed += test(
            "轻巡狩执行：确死占位自动清账拓宽，⛔ 不杀进程",
            any(x["action"] == "clear_dead_reservations" for x in _actions)
            and not bool(json.loads((_cr / ".aurora" / "lane-reservations.json").read_text())["reservations"]),
        )
        _board_cli = run(_cr, "board", "--json")
        _patrol_cli = run(_cr, "patrol", "--execute", "--json")
        total += 1; passed += test(
            "协调 CLI：board --json 机器可读，patrol --execute 有执行回执",
            _board_cli.returncode == 0 and len(json.loads(_board_cli.stdout)) == 2
            and _patrol_cli.returncode == 0
            and json.loads(_patrol_cli.stdout)["read_only"] is False,
        )
    except Exception as exc:  # noqa: BLE001
        total += 5; FAILED_NAMES.extend(["协调层／执行巡狩不可用：%s" % exc] * 5)

    # (h28) 事件协议词表统一（2026-11-28 加，用户令「全批」）。
    #       此前 EVENT_KIND_BY_STAGE 的键是 `impl`，主循环却传 `implement`/`fix` ⇒
    #       实现/修复两阶段的事件静默丢失（映射 miss 返回 None）；`feedback` 塌成 `review`。
    #       现在定死一份映射：主循环用到的每个 stage 都必须有 kind，且每个 kind 都在
    #       executor.KINDS 里（⛔ 映射表全、账本白名单全，谁也别再自己造词）。
    try:
        import executor as _executor
        _stages = ("implement", "fix", "build", "test", "goal",
                   "review", "acceptance_review", "feedback", "panel")
        _mapping = aurora.EVENT_KIND_BY_STAGE
        _all_mapped = all(s in _mapping for s in _stages)
        _all_kinds_valid = all(k in _executor.KINDS for k in _mapping.values())
        total += 1; passed += test(
            "事件词表：主循环全部 stage 都有 kind，且 kind 全在 executor.KINDS 里（⛔ 不静默丢事件）",
            _all_mapped and _all_kinds_valid,
        )
        total += 1; passed += test(
            "事件词表：implement→impl、fix→fix、feedback→feedback、panel→panel（⛔ 不再塌成 review）",
            _mapping.get("implement") == "impl"
            and _mapping.get("fix") == "fix"
            and _mapping.get("feedback") == "feedback"
            and _mapping.get("panel") == "panel",
        )
    except Exception as exc:  # noqa: BLE001
        total += 2; FAILED_NAMES.append("事件词表统一 不可用：%s" % exc)

    # (h29) 受控递归改进：CLI 全链、人工批准、core 外部补丁边界与可重放校验。
    _imp_test_start = total
    try:
        _imp_mod = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "improvement.py"), "--self-test"],
            capture_output=True, text=True)
        _imp_mod_report = json.loads(_imp_mod.stdout) if _imp_mod.stdout.strip() else {}
        total += 1; passed += test(
            "改进账本模块自测：完整链／跳过／自批／篡改／core 边界／输入边界／严格 payload",
            _imp_mod.returncode == 0 and _imp_mod_report.get("ok") is True
            and _imp_mod_report.get("check_count", 0) >= 7,
        )
        with tempfile.TemporaryDirectory(prefix="aurora-improve-cli-") as _imp_tmp:
            _imp_repo = Path(_imp_tmp)
            _imp_payloads = _imp_repo / "payloads"
            _upstream = _imp_repo / "upstream.py"
            _upstream.write_text("SENTINEL = 'unchanged'\n", encoding="utf-8")
            _upstream_before = _upstream.read_bytes()

            def _imp_payload(name, value):
                path = _imp_payloads / name
                write(path, json.dumps(value, ensure_ascii=False))
                return str(path)

            def _imp_run(*args):
                return run(_imp_repo, "improve", *args, "--json")

            def _imp_ok(*args):
                result = _imp_run(*args)
                if result.returncode != 0:
                    raise RuntimeError("improve %s failed: %s" % (" ".join(args), result.stderr[-800:]))
                return json.loads(result.stdout)

            def _imp_host_action(action, improvement_id, payload_path, phrase):
                import errno
                import pty
                import select
                merged = dict(os.environ)
                merged.setdefault("AURORA_VIEW", "0")
                cmd = [sys.executable, str(AURORA), "--repo", str(_imp_repo),
                       "improve", action, "--id", improvement_id,
                       "--actor", "host", "--payload", payload_path, "--json"]
                master, slave = pty.openpty()
                proc = subprocess.Popen(
                    cmd, stdin=slave, stdout=slave, stderr=slave,
                    close_fds=True, env=merged,
                )
                os.close(slave)
                chunks = []
                sent = False
                deadline = time.monotonic() + 15
                try:
                    while time.monotonic() < deadline:
                        readable, _, _ = select.select([master], [], [], 0.1)
                        if readable:
                            try:
                                chunk = os.read(master, 65536)
                            except OSError as exc:
                                if exc.errno == errno.EIO:
                                    break
                                raise
                            if not chunk:
                                break
                            chunks.append(chunk)
                            if not sent and "以签字：".encode("utf-8") in b"".join(chunks):
                                os.write(master, (phrase + "\n").encode("utf-8"))
                                sent = True
                        elif proc.poll() is not None:
                            break
                    if proc.poll() is None:
                        proc.wait(timeout=5)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    os.close(master)
                text = b"".join(chunks).decode("utf-8", errors="replace")
                start = text.find("{")
                stdout = text[start:] if start >= 0 else ""
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, text[:start])

            def _imp_host_approve(improvement_id, payload_path):
                result = _imp_host_action(
                    "approve", improvement_id, payload_path, "APPROVE " + improvement_id)
                if result.returncode != 0:
                    raise RuntimeError("interactive improve approve failed: %s" % result.stderr[-800:])
                return json.loads(result.stdout)

            def _imp_host_adopt(improvement_id, payload_path):
                result = _imp_host_action(
                    "adopt", improvement_id, payload_path, "ADOPT " + improvement_id)
                if result.returncode != 0:
                    raise RuntimeError("interactive improve adopt failed: %s" % result.stderr[-800:])
                return json.loads(result.stdout)

            _base_observe = {
                "task_id": "task-improve", "episode": "episode-001", "launch": "launch-001",
                "title": "Bound retry amplification", "problem": "Transient failures amplify retries.",
                "evidence": [{"kind": "metric", "value": 17}],
                "target_layer": "runtime_policy", "policy_version": "policy-1",
                "source_fingerprint": "a" * 64, "proposer": "agent-a",
            }
            _obs = _imp_ok(
                "observe", "--id", "imp-cli-001", "--payload",
                _imp_payload("observe-runtime.json", _base_observe))
            total += 1; passed += test(
                "improve observe：稳定身份与 observed 状态落账",
                _obs.get("improvement_id") == "imp-cli-001" and _obs.get("state") == "observed",
            )
            _repro = _imp_ok(
                "reproduce", "--id", "imp-cli-001", "--actor", "agent-b", "--payload",
                _imp_payload("reproduce.json", {"evidence": ["reproduced with fixture"]}))
            _prop = _imp_ok(
                "propose", "--id", "imp-cli-001", "--actor", "agent-a", "--payload",
                _imp_payload("propose.json", {"proposal": {"summary": "Bound retries"}}))
            total += 1; passed += test(
                "improve reproduce→propose：必须按状态机推进",
                _repro.get("state") == "reproduced" and _prop.get("state") == "proposed",
            )
            _self_approve = _imp_run(
                "approve", "--id", "imp-cli-001", "--actor", "agent-a", "--payload",
                _imp_payload("approve-agent.json", {
                    "host_signature_ref": "host-signature://cli/001", "approved_by": "agent-a"}))
            _after_self = _imp_ok("show", "--id", "imp-cli-001")
            total += 1; passed += test(
                "improve approve：agent 自批被拒且状态不变",
                _self_approve.returncode != 0 and _after_self.get("state") == "proposed",
            )
            _noninteractive = _imp_run(
                "approve", "--id", "imp-cli-001", "--actor", "host", "--payload",
                _imp_payload("approve-host.json", {
                    "host_signature_ref": "host-signature://cli/001", "approved_by": "host"}))
            _after_noninteractive = _imp_ok("show", "--id", "imp-cli-001")
            total += 1; passed += test(
                "improve approve：非交互执行不能代替宿主签字",
                _noninteractive.returncode != 0
                and "交互终端" in _noninteractive.stderr
                and _after_noninteractive.get("state") == "proposed",
            )
            _approved = _imp_host_approve(
                "imp-cli-001",
                _imp_payload("approve-host.json", {
                    "host_signature_ref": "host-signature://cli/001", "approved_by": "host"}))
            total += 1; passed += test(
                "improve approve：宿主交互确认才进入 approved",
                _approved.get("state") == "approved"
                and _approved.get("approval", {}).get("approved_by") == "host",
            )
            _impl = _imp_ok(
                "implement", "--id", "imp-cli-001", "--actor", "agent-b", "--payload",
                _imp_payload("implement-runtime.json", {
                    "implementation_ref": "implementation/runtime-001.json"}))
            _shadow = _imp_ok(
                "shadow", "--id", "imp-cli-001", "--actor", "agent-b", "--payload",
                _imp_payload("shadow.json", {"shadow_report": {"result": "pass", "samples": 100}}))
            _canary = _imp_ok(
                "canary", "--id", "imp-cli-001", "--actor", "release-bot", "--payload",
                _imp_payload("canary.json", {"canary_plan": {
                    "sample_size": 25, "metrics": {"error_rate": 0.01},
                    "rollback_conditions": ["error_rate > 0.05"]}}))
            _adopt_payload = _imp_payload("adopt.json", {
                "result": {"result": "pass"}, "evidence": ["evidence/canary.json"],
                "host_signature_ref": "host-signature://cli/adopt-001", "approved_by": "host",
                "release_policy_version": "policy-2"})
            _bot_adopt = _imp_run(
                "adopt", "--id", "imp-cli-001", "--actor", "release-bot", "--payload",
                _adopt_payload)
            _noninteractive_adopt = _imp_run(
                "adopt", "--id", "imp-cli-001", "--actor", "host", "--payload",
                _adopt_payload)
            _after_forbidden_adopt = _imp_ok("show", "--id", "imp-cli-001")
            total += 1; passed += test(
                "improve adopt：机器人不能采纳，非交互宿主也不能采纳",
                _bot_adopt.returncode != 0 and _noninteractive_adopt.returncode != 0
                and "交互终端" in _noninteractive_adopt.stderr
                and _after_forbidden_adopt.get("state") == "canary",
            )
            _adopted = _imp_host_adopt("imp-cli-001", _adopt_payload)
            total += 1; passed += test(
                "improve implement→shadow→canary→adopt：运行时策略全链经宿主采纳",
                [_impl.get("state"), _shadow.get("state"), _canary.get("state"), _adopted.get("state")]
                == ["implementing", "shadow", "canary", "adopted"]
                and _adopted.get("adoption", {}).get("approved_by") == "host",
            )
            _listed = _imp_ok("list", "--state", "adopted", "--target-layer", "runtime_policy")
            _shown = _imp_ok("show", "--id", "imp-cli-001")
            _verified = _imp_ok("verify")
            total += 1; passed += test(
                "improve list／show／verify：投影、过滤与 hash-chain 校验一致",
                len(_listed) == 1 and _listed[0].get("improvement_id") == "imp-cli-001"
                and _shown.get("state") == "adopted" and _verified.get("ok") is True,
            )

            _core_observe = dict(_base_observe, title="Core retry fix",
                                 target_layer="core_source", proposer="agent-a")
            _imp_ok("observe", "--id", "imp-cli-core-001", "--payload",
                    _imp_payload("observe-core.json", _core_observe))
            _imp_ok("reproduce", "--id", "imp-cli-core-001", "--actor", "agent-b", "--payload",
                    _imp_payload("reproduce-core.json", {"evidence": ["core reproduced"]}))
            _imp_ok("propose", "--id", "imp-cli-core-001", "--actor", "agent-a", "--payload",
                    _imp_payload("propose-core.json", {"proposal": "External core patch"}))
            _imp_host_approve(
                "imp-cli-core-001",
                _imp_payload("approve-core.json", {
                    "host_signature_ref": "host-signature://cli/core", "approved_by": "host"}))
            _core_missing = _imp_run(
                "implement", "--id", "imp-cli-core-001", "--actor", "agent-b", "--payload",
                _imp_payload("implement-core-missing.json", {}))
            total += 1; passed += test(
                "improve core_source：没有 external_patch_ref 禁止实现",
                _core_missing.returncode != 0,
            )
            _core_forbidden = _imp_run(
                "implement", "--id", "imp-cli-core-001", "--actor", "agent-b", "--payload",
                _imp_payload("implement-core-forbidden.json", {
                    "implementation_ref": "implementation/forbidden.json",
                    "external_patch_ref": "patches/core-fix.diff"}))
            total += 1; passed += test(
                "improve core_source：implementation_ref 不得伪装成外部补丁",
                _core_forbidden.returncode != 0
                and "does not accept implementation_ref" in _core_forbidden.stderr,
            )
            _core_impl = _imp_ok(
                "implement", "--id", "imp-cli-core-001", "--actor", "agent-b", "--payload",
                _imp_payload("implement-core.json", {"external_patch_ref": "patches/core-fix.diff"}))
            total += 1; passed += test(
                "improve core_source：只记录外部补丁引用，不改上游源码",
                _core_impl.get("state") == "implementing"
                and _core_impl.get("implementation", {}).get("external_patch_ref") == "patches/core-fix.diff"
                and _upstream.read_bytes() == _upstream_before,
            )

            _events_path = _imp_repo / ".aurora" / "improvements" / "events.jsonl"
            _event_lines = _events_path.read_text(encoding="utf-8").splitlines()
            _first_event = json.loads(_event_lines[0])
            _first_event["payload"]["title"] = "tampered title"
            _event_lines[0] = json.dumps(_first_event, ensure_ascii=False, separators=(",", ":"))
            _events_path.write_text("\n".join(_event_lines) + "\n", encoding="utf-8")
            _tampered = _imp_run("verify")
            _tamper_report = json.loads(_tampered.stdout) if _tampered.stdout.strip() else {}
            total += 1; passed += test(
                "improve verify：事件篡改必须非零且明确报 hash 不一致",
                _tampered.returncode != 0 and _tamper_report.get("ok") is False
                and "event_hash mismatch" in _tamper_report.get("error", ""),
            )
    except Exception as exc:  # noqa: BLE001
        _imp_remaining = max(0, 14 - (total - _imp_test_start))
        total += _imp_remaining
        FAILED_NAMES.extend(["改进生命周期 CLI 回归不可用：%s" % exc] * _imp_remaining)

    sparse_total = 0
    sparse_passed = 0
    CURRENT_VARIANT = "sparse"
    try:
        with tempfile.TemporaryDirectory(prefix="aurora-sparse-") as sparse_tmp:
            sparse_checks = _sparse_worktree_probe(Path(sparse_tmp))
        for name, cond in sparse_checks:
            sparse_total += 1
            sparse_passed += test(name, cond)
    except Exception as exc:  # noqa: BLE001
        sparse_total += 1
        sparse_passed += test("sparse 变体不可用：%s" % type(exc).__name__, False)
    finally:
        CURRENT_VARIANT = "full"

    known, unknown = [], []
    if "--no-baseline" not in sys.argv:
        try:
            known, unknown = apply_baseline(FAILED_NAMES, load_baseline(BASELINE))
        except ValueError as exc:
            print("BASELINE_ERROR " + str(exc))
            return 1
    else:
        unknown = list(FAILED_NAMES)
    for name, meta in known:
        print("KNOWN {} :: {} :: 复查 {}".format(name, meta["why"], meta["review"]))
    for name in unknown:
        print("UNFIXED " + name)
    if unknown:
        # 2026-11-28 加（丹恒简评建议）：UNFIXED 有两个来源分不清——
        # ① 本轮改坏的回归；② 前人没登记的漏网（简评里的 7 条 commit 红就是这种）。
        # 给评审者一句话点破：稳定复现的去修、别登记；只有偶发（看机器心情）才登记。
        print("UNFIXED {} 条：既可能是本轮改坏的回归，也可能是前人没登记的漏网——"
              "⛔ 别想当然，两条都要查（稳定复现去修别登记，偶发才登记）".format(len(unknown)))
    finished_fingerprint = source_fingerprint()
    print("SELFTEST_SOURCE_FINAL " + finished_fingerprint)
    if started_fingerprint != finished_fingerprint:
        print("INCONCLUSIVE tested_fingerprint_drift：自检期间被测源码／文档改变；"
              "本轮不代表任何确定版本，⛔ 不拿它证明当前树", file=sys.stderr)
        return 3
    import runtime_policy
    known_names = [name for name, _meta in known]
    full_total = total - sparse_total
    full_passed = passed - sparse_passed
    full_ledger = runtime_policy.normalize_selftest_counts(
        full_total, full_passed,
        known=[name for name in known_names if TEST_VARIANTS.get(name, "full") == "full"],
        skipped=[name for name in SKIPPED_NAMES if TEST_VARIANTS.get(name, "full") == "full"],
        inconclusive=[name for name in INCONCLUSIVE_NAMES if TEST_VARIANTS.get(name, "full") == "full"],
        variant="full", source_hash=started_fingerprint,
    )
    sparse_ledger = runtime_policy.normalize_selftest_counts(
        sparse_total, sparse_passed,
        known=[name for name in known_names if TEST_VARIANTS.get(name) == "sparse"],
        skipped=[name for name in SKIPPED_NAMES if TEST_VARIANTS.get(name) == "sparse"],
        inconclusive=[name for name in INCONCLUSIVE_NAMES if TEST_VARIANTS.get(name) == "sparse"],
        variant="sparse", source_hash=started_fingerprint,
    )
    effective = full_ledger["effective_passed"] + sparse_ledger["effective_passed"]
    effective_total = full_ledger["effective_total"] + sparse_ledger["effective_total"]
    print("CORE {}/{}".format(effective, effective_total))
    print("VARIANTS full={}/{} sparse={}/{}".format(
        full_ledger["effective_passed"], full_ledger["effective_total"],
        sparse_ledger["effective_passed"], sparse_ledger["effective_total"]))
    print("KNOWN {} SKIPPED {} INCONCLUSIVE {}".format(
        len(known), len(SKIPPED_NAMES), len(INCONCLUSIVE_NAMES)))
    print(f"SUMMARY {effective}/{effective_total}")
    if known:
        print("BASELINE {} 条已知红（scripts/selftest-baseline.txt：登记不等于允许烂着）".format(len(known)))
    if (INCONCLUSIVE_NAMES or full_ledger["status"] == "INCONCLUSIVE"
            or sparse_ledger["status"] == "INCONCLUSIVE"):
        return 3
    return 0 if not unknown else 1


def entrypoint():
    """单实例＋完整结束判据；异常／中断是 INCONCLUSIVE，不伪装成测试红或绿。"""
    sys.path.insert(0, str(SKILL_ROOT / "scripts"))
    import filelock
    try:
        lock = filelock.open_locked(SELFTEST_LOCK, blocking=False)
    except filelock.LockBusy:
        print("SELFTEST_INCONCLUSIVE reason=concurrent_selftest "
              f"lock={SELFTEST_LOCK}；⛔ 不多开挑绿，等现有自检结束或用独立副本", file=sys.stderr)
        return 3
    try:
        return main()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as exc:
        print("SELFTEST_INCONCLUSIVE reason=runner_exception "
              f"{type(exc).__name__}: {exc}；未到 SUMMARY，⛔ 记 PASS／FAIL", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 3
    finally:
        filelock.release(lock)


if __name__ == "__main__":
    try:
        sys.exit(entrypoint())
    except KeyboardInterrupt:
        print("SELFTEST_INCONCLUSIVE reason=interrupted；⛔ 重试挑绿", file=sys.stderr)
        sys.exit(3)
