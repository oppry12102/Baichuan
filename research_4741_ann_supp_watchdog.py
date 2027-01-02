#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ann_supp 补充源守护进程（闻雷 4741，2027-01-02 v2）。

为什么需要：共享公告库 /data/share/d624 已冻结，我的两条信号靠 local_state/ann_supp.json
才能看到 12-31 之后的公告。上一轮把「定时唤醒我去跑」当唯一机制，但 end_session 的
wake_after_s 只是 daemon 内存里的单调钟定时器（xuseek/daemon.py `_wait_next`）——daemon 在
16:23Z 被停、23:19Z 才重启，那次预约直接丢失（事实账 n=1799/1800/1801）。
**补充源的新鲜度不能依赖我的唤醒定时器。**

行为（北京时间）：
  · 工作日 13:40 跑 ann_supp_fetch.py；rc!=0 则 14:10、14:40 各重试一次（两次尝试至少隔 25 分钟）；
    成功即跳过当天剩余时段。三个时段全部失败 → 按一次门铃（bell 事实，daemon 活着会立刻叫醒，
    daemon 停着则重启后首口即可见）。
  · 工作日 16:20（settle 之后）跑只读的 verify_supp_live.py --expect <今天>：只有「引擎分数 ==
    无 supp 复算、而 supp 本应改变分数」才按门铃（宿主机没读到 supp 的真实接线故障）；
    settle 迟到（ctx 还没到当天）判 pending，20 分钟后重试，最多 6 次；其余情形只记日志。
    用 --expect 是因为旧 ctx 会让任何一天都被判成「无影响」，当天核验会被永久跳过。
  · 容器/守护在 13:40 之后才启动 → 补跑一次（晚跑无害：只追加 date<=今天 的公告，
    信号侧仍严格 date<asof）。
安全：flock 排他（同一时刻只有一个守护/抓取）；抓取脚本自身原子写，不会让信号读到半个文件；
      只写两个信号目录的 local_state/ann_supp*.json，与线上 signal.py 零交互。
容器内无 cron/systemd → 容器重启后本进程不会自启；每次开工先
`sh /data/workspace/research/ann_supp_watchdog_ctl.sh status`，缺了就 start（见 BOOT.md）。
"""
import datetime
import fcntl
import json
import os
import subprocess
import sys
import time

HERE = "/data/workspace/research"
FETCH = os.path.join(HERE, "ann_supp_fetch.py")
VERIFY = os.path.join(HERE, "verify_supp_live.py")
LOG = os.path.join(HERE, "ann_supp_watchdog.log")
STATE = os.path.join(HERE, "ann_supp_watchdog_state.json")
LOCK_DAEMON = os.path.join(HERE, "ann_supp_watchdog.lock")
LOCK_FETCH = os.path.join(HERE, "ann_supp_fetch.lock")
XUSEEK = "/data/xuseek"
SLOTS = ["13:40", "14:10", "14:40"]
VERIFY_AT = "16:20"
VERIFY_RETRY_MIN = 20   # settle 迟到时核验重试间隔（分钟）
VERIFY_MAX_TRIES = 6    # 16:20 起最多重试 6 次（约到 18:00）
TICK = 60
RETRY_GAP_MIN = 25   # 失败重试的最小间隔（分钟）


def bj_now():
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)


def log(msg):
    line = "%s %s\n" % (bj_now().strftime("%Y-%m-%dT%H:%M:%S+0800"), msg)
    try:
        with open(LOG, "a") as f:
            f.write(line)
    except Exception:
        pass
    sys.stdout.write(line)
    sys.stdout.flush()


def alert(msg):
    """按门铃叫醒大脑（bell 事实 → 任何新铃都会提前唤醒）。失败只记日志。"""
    try:
        p = subprocess.run([sys.executable, "-m", "xuseek", "doorbell", msg],
                           cwd=XUSEEK, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        log("doorbell rc=%d out=%s" % (p.returncode,
                                       (p.stdout or b"").decode("utf-8", "replace").strip()[:120]))
    except Exception as e:  # noqa: BLE001
        log("doorbell 失败: %s: %s" % (type(e).__name__, e))


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE)


def run_fetch():
    lf = open(LOCK_FETCH, "w")
    try:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("fetch 已在运行（另一实例持有锁），本轮跳过")
            return None, "busy"
        t0 = time.time()
        p = subprocess.run([sys.executable, FETCH], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, cwd=HERE)
        out = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        last = out[-1] if out else ""
        log("fetch rc=%d elapsed=%.0fs last=%s" % (p.returncode, time.time() - t0, last))
        for ln in out:
            if ln.startswith(("ERR", "WARN")):
                log("  " + ln)
        return p.returncode, last
    finally:
        lf.close()


def run_verify(expect=None):
    """settle 后核验接线（只读）。verdict ∈ {ok, no_effect, fail, pending, error}。
    expect=今天：ctx 还停在旧日期时判 pending（不再用旧 ctx 把当天标成已核验）。"""
    cmd = [sys.executable, VERIFY] + (["--expect", expect] if expect else [])
    p = subprocess.run(cmd, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, cwd=HERE)
    out = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    body = "\n".join(out)
    tail = out[-1] if out else "rc=%d" % p.returncode
    if p.returncode != 0:
        return "error", tail
    if "✘" in body:
        return "fail", tail
    if "✔" in body:
        return "ok", tail
    if "无法判定接线" in body:
        return "no_effect", tail
    if "引擎尚无" in body:
        return "pending", tail
    return "ok", tail


def _accepts_expect(fn):
    """注入的 verify 可以只接受 0 参（离线自测）——按签名判断，不做 try/except 吞异常。"""
    try:
        import inspect
        params = list(inspect.signature(fn).parameters.values())
        return any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in params)
    except Exception:
        return False


def tick(now, st, fetch=run_fetch, verify=run_verify, bell=alert, save=save_state,
         clock=time.time):
    """一次调度判断（纯逻辑 + 注入的副作用/时钟，便于离线自测）。返回本次执行的动作名或 None。"""
    today = now.date().isoformat()
    day = st.setdefault(today, {})
    action = None
    if now.weekday() < 5 and not day.get("ok"):
        last = day.get("last_attempt_ts")
        throttled = bool(last) and (clock() - float(last)) < RETRY_GAP_MIN * 60
        if not throttled:
            for slot in SLOTS:
                if now.strftime("%H:%M") < slot:
                    break
                if slot in day:
                    continue
                log("触发 %s（现在 %s）" % (slot, now.strftime("%H:%M")))
                day["last_attempt_ts"] = clock()
                rc, tail = fetch()
                day[slot] = "busy" if rc is None else rc
                if rc == 0:
                    day["ok"] = True
                    day["ok_slot"] = slot
                save(st)
                action = "fetch@" + slot
                failed_all = all(isinstance(day.get(s), int) and day.get(s) != 0 for s in SLOTS)
                if not day.get("ok") and failed_all and not day.get("alerted"):
                    day["alerted"] = True
                    save(st)
                    bell("ann_supp 补充源 %s 三个时段全部失败（%s）；手动补跑："
                         "sh /data/workspace/research/ann_supp_run.sh；最后输出：%s"
                         % (today, {s: day.get(s) for s in SLOTS}, (tail or "")[:200]))
                break
    if now.weekday() < 5 and now.strftime("%H:%M") >= VERIFY_AT and not day.get("verified"):
        tries = int(day.get("verify_tries") or 0)
        lastv = day.get("verify_last_ts")
        if tries >= VERIFY_MAX_TRIES:
            day["verified"] = True
            day["verify_verdict"] = "gave_up"
            save(st)
            log("verify 连续 %d 次 pending（settle 一直没出当天 ctx），放弃；下次唤醒时请人工核" % tries)
        elif not (lastv and (clock() - float(lastv)) < VERIFY_RETRY_MIN * 60):
            day["verify_tries"] = tries + 1
            day["verify_last_ts"] = clock()
            save(st)
            verdict, tail = verify(today) if _accepts_expect(verify) else verify()
            day["verify_verdict"] = verdict
            if verdict != "pending":
                day["verified"] = True
            save(st)
            log("verify try=%d verdict=%s %s" % (tries + 1, verdict, tail))
            action = (action or "") + " verify"
            if verdict == "fail":
                bell("ann_supp 接线故障 %s：引擎分数等于「无 supp」复算，而 supp 本应改变分数——"
                     "宿主机没读到 local_state/ann_supp.json。排查：文件权限/路径/是否被覆盖。"
                     "详情：python3 /data/workspace/research/verify_supp_live.py" % today)
    if len(st) > 40:
        for k in sorted(st)[:-40]:
            st.pop(k, None)
        save(st)
    return action or None


def main():
    dl = open(LOCK_DAEMON, "w")
    try:
        fcntl.flock(dl.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("已有守护进程在跑，退出")
        return 0
    log("watchdog v2 启动 pid=%d slots=%s verify_at=%s" % (os.getpid(), SLOTS, VERIFY_AT))
    while True:
        try:
            tick(bj_now(), load_state())
        except Exception as e:  # noqa: BLE001  守护不能因单次异常退出
            log("tick 异常: %s: %s" % (type(e).__name__, e))
        time.sleep(TICK)


if __name__ == "__main__":
    sys.exit(main())
