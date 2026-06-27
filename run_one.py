"""单个 skill×实验 的分析执行器,供 workflow 的 agent 调用。
用法: run_one.py <skill_name> <skill_path> <experiment_id> <date> <scene> [runid]
流程: sync_skill 上传 → start_agent_analysis(强制点名skill触发语) → 30秒体检(真抽风自动重发1次)→ 轮询到完成 → 分类(healthy/truncated/stuck)。
全程走 .env 配的 pre 环境。结果 JSON 存 /tmp/wf_<runid>_<scene>_<expid>.json(runid 防多批串)。
NOTIFY 行 = 需要透出给主页面的状态变化。
"""
import sys, asyncio, json, time, pathlib
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import dotenv
dotenv.load_dotenv(_HERE / ".env", override=True)
from tools import sync_skill, agent_analysis, run_details

SKILL_NAME, SKILL_PATH, EXPID, DATE, SCENE = sys.argv[1:6]
RUNID = sys.argv[6] if len(sys.argv) > 6 else "r"


def trigger(scene, expid, date):
    return (
        f"用 {SKILL_NAME} 这个 skill 分析{scene}场景实验 {expid}，"
        f"时间范围固定取 {date} 这一天（START_DATE 和 END_DATE 都用 {date}），"
        "严格按该 skill 的 SQL 模板和口径执行（GROUPING SETS、run_adhoc engine_type=15），"
        "输出 markdown 报告，下钻维度按 skill 约定全部走（含 age_range、含二级分区 Top10），不要漏维度。"
    )


async def _check(tid):
    """返回 (verdict, d)。verdict: stuck=真抽风 / running=正常在跑 / done=完成。
    真抽风判据:run_adhoc=0 且末态 [tool_call]/空(没进入SQL就停)。
    """
    try:
        d = await run_details.get_run_details(tid, diagnose=True)
    except Exception:
        return "running", None
    s = d.get("stats", {})
    adhoc = sum(1 for t in s.get("tool_durations", []) if t["tool"] == "run_adhoc")
    rep = (d.get("final_report") or "").strip()
    stuck = adhoc == 0 and (rep.startswith("[tool_call]") or rep == "")
    if stuck:
        return "stuck", d
    if d.get("status") == "completed":
        return "done", d
    return "running", d


async def _launch():
    r = await agent_analysis.start_agent_analysis(message=trigger(SCENE, EXPID, DATE), experiment_id=int(EXPID))
    return r["thread_id"]


async def main():
    # 1. 上传 skill(幂等,原样)
    s = await sync_skill.sync_skill(SKILL_NAME, skill_md_path=SKILL_PATH)
    print(f"SYNC {s['action']} {s['bytes']}B", flush=True)
    # 2. 发起
    tid = await _launch()
    print(f"THREAD {tid}", flush=True)
    # 3. 30秒早期体检 + 最多重发1次,重发后再体检确认
    await asyncio.sleep(30)
    v, _ = await _check(tid)
    if v == "stuck":
        print(f"NOTIFY {SCENE} {EXPID} 抽风(run_adhoc=0+[tool_call]),自动重发1次", flush=True)
        tid = await _launch()
        print(f"THREAD_RETRY {tid}", flush=True)
        await asyncio.sleep(30)
        v2, _ = await _check(tid)
        if v2 == "stuck":
            print(f"NOTIFY {SCENE} {EXPID} 重发后仍抽风,暂停该实验", flush=True)
            print(f"RESULT scene={SCENE} exp={EXPID} verdict=stuck_giveup thread={tid}", flush=True)
            return
        else:
            print(f"NOTIFY {SCENE} {EXPID} 重发后已恢复正常,继续", flush=True)
    else:
        print(f"NOTIFY {SCENE} {EXPID} 30秒体检正常", flush=True)
    # 4. 轮询到完成
    deadline = time.time() + 1320
    last = None
    while time.time() < deadline:
        await asyncio.sleep(25)
        v, d = await _check(tid)
        if d:
            last = d
            s2 = d.get("stats", {})
            print(f"POLL verdict={v} tools={s2.get('tool_calls')} step={s2.get('running_step')} dur={s2.get('total_duration_human')}", flush=True)
        if v == "done":
            break
    # 5. 分类输出:healthy / truncated(截断,SQL跑了但报告不完整) / stuck
    if last:
        json.dump(last, open(f"/tmp/wf_{RUNID}_{SCENE}_{EXPID}.json", "w"), ensure_ascii=False)
        rep = last.get("final_report") or ""
        adhoc = len([t for t in last.get("stats", {}).get("tool_durations", []) if t["tool"] == "run_adhoc"])
        if adhoc == 0 and (rep.strip().startswith("[tool_call]") or rep.strip() == ""):
            verdict = "stuck"          # 真抽风
        elif adhoc >= 1 and len(rep) < 2000:
            verdict = "truncated"      # SQL跑了但报告不完整(平台侧:截断/空轮,MCP管不了→给链接)
        else:
            verdict = "healthy"
        print(f"RESULT scene={SCENE} exp={EXPID} verdict={verdict} report_len={len(rep)} run_adhoc={adhoc} thread={last.get('thread_id')}", flush=True)
    else:
        print(f"RESULT scene={SCENE} exp={EXPID} verdict=no_data", flush=True)


asyncio.run(main())
