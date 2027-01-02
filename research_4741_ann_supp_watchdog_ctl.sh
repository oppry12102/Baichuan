#!/bin/sh
# ann_supp 补充源守护进程启停（容器内无 cron/systemd；每次开工先 status，缺了就 start）。
# 用法：sh /data/workspace/research/ann_supp_watchdog_ctl.sh {status|start|stop|restart}
DIR=/data/workspace/research
PIDFILE=$DIR/ann_supp_watchdog.pid
PY=python3
SCRIPT=$DIR/ann_supp_watchdog.py

pidof_wd() {
  ps -eo pid,args | grep "[a]nn_supp_watchdog\.py" | grep -v "bin/sh" | awk '{print $1}' | head -1
}

case "${1:-status}" in
  status)
    p=$(pidof_wd)
    if [ -n "$p" ]; then echo "running pid=$p"; tail -3 $DIR/ann_supp_watchdog.log; exit 0
    else echo "NOT running"; exit 1; fi ;;
  start)
    if [ -n "$(pidof_wd)" ]; then echo "already running pid=$(pidof_wd)"; exit 0; fi
    cd $DIR || exit 2
    setsid nohup $PY ./ann_supp_watchdog.py >> $DIR/ann_supp_watchdog.stdout 2>&1 < /dev/null &
    sleep 4
    p=$(pidof_wd)
    if [ -n "$p" ]; then echo "$p" > $PIDFILE; echo "started pid=$p"; tail -1 $DIR/ann_supp_watchdog.log; exit 0
    else echo "FAILED to start"; tail -5 $DIR/ann_supp_watchdog.stdout; exit 1; fi ;;
  stop)
    p=$(pidof_wd)
    if [ -n "$p" ]; then kill "$p"; sleep 2; echo "stopped pid=$p"; else echo "not running"; fi; exit 0 ;;
  restart)
    sh "$0" stop; sh "$0" start ;;
  *) echo "usage: $0 {status|start|stop|restart}"; exit 2 ;;
esac
