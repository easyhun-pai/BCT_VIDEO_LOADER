"""python -m review <command> ...

  sites                          등록된 현장
  days SITE [--month YYYY-MM]    MinIO 에 데이터가 있는 날짜와 건수
  list SITE DATE [필터…]         하루치 이벤트 (Influx 조인: 판정·점수·사유)
  check-influx SITE DATE         Influx 필드·조인율·시각차 검증
  resolve SITE MEMO.txt          텔레그램 메모(HHMM BCT) → 이벤트 ID
  fetch SITE (--ids-file F | --ids a,b | DATE --bct.. --verdict..)  클립 다운로드
  user add|list|del [ID]         웹 로그인 계정 (users.local.json, PBKDF2 해시)
  report SITE FROM TO [--gap 300] 기간 출입 통계 리포트 (시도 세션 · BCT/일별/시간대 · 사유 · PDF)
  models SITE                    엣지노드 탐지 모델 정보 갱신 (SSH, 웹 헤더에 표시)
  sync [SITE] [--dry-run]        오탐 영상 NAS 반영 (오탐 항목: 안전고리→hook, 안전모·하네스→ppe)
  perf make SITE|all MONTH       월간 성능 검수 표본 만들기 (BCT 당 N건, 승인/거부 반반 + 일자·시간대 분산). 채점은 웹 :8502
  perf show SITE|all MONTH       표본 분포·진행 상황
  perf extend SITE|all MONTH --per-bct 200   채점은 그대로 두고 BCT 당 표본을 늘림 (층화 순서를 이어서)
  perf report SITE MONTH         채점 결과 리포트 (HTML·PDF·CSV) — 웹의 '리포트 만들기'와 같음
  perf combined SITE|all MONTH   현장 하나(SITE) 또는 모든 현장을 합친(all) 리포트 PDF 한 부
  perf retrain all MONTH         오탐·미탐 이벤트의 추가 학습용 클립 목록 (retrain_clips.json · retrain_event_ids.txt)
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

from tabulate import tabulate

from . import config as cfgmod
from .access import SiteAccess
from .catalog import Event, list_bcts, list_days, list_events, minio_client, parse_event_id
from .download import fetch_events, write_fetch_log
from .influx import join_events, query_day, reasons_from
from .memo import nearby, parse_memo, resolve


# ── 공통 ─────────────────────────────────────────────────────────────────
def _client(site, acc: SiteAccess):
    site.require_secrets()
    return minio_client(acc.minio_endpoint, site.minio_access, site.minio_secret, site.minio_secure)


def _influx_rows(site, acc: SiteAccess, date: str, tz: str) -> list[dict]:
    inf = site.influx
    return query_day(acc.influx_url, site.influx_token, inf.get("org", "mithril"),
                     inf.get("bucket", "gate_events"), inf.get("measurement", "gate_event"), date, tz)


def _bct_arg(v: str | None) -> list[str] | None:
    if not v:
        return None
    out = []
    for x in v.split(","):
        x = x.strip().lower()
        if not x:
            continue
        out.append(x if x.startswith("bct") else f"bct{int(x)}")
    return out


def _in_window(ev: Event, t_from: str | None, t_to: str | None) -> bool:
    hhmm = ev.hhmm
    if t_from and hhmm < t_from.replace(":", ""):
        return False
    if t_to and hhmm > t_to.replace(":", ""):
        return False
    return True


# ── 명령 ─────────────────────────────────────────────────────────────────
def cmd_sites(a, st):
    rows = [(s.code, s.name, s.access, ",".join(s.cameras), len(s.bcts),
             "OK" if s.minio_access else "없음") for s in st.sites.values()]
    print(tabulate(rows, headers=["code", "name", "access", "cameras", "bcts", "secrets"]))
    root, src = st.resolve_out_root()
    print(f"\n저장 루트: {root}  ({src})")
    return 0


def cmd_days(a, st):
    site = st.site(a.site)
    with SiteAccess(site) as acc:
        c = _client(site, acc)
        days = list_days(c, site.minio_bucket)
    rows = []
    for d, per in days.items():
        if a.month and not d.startswith(a.month):
            continue
        rows.append([d, sum(per.values())] + [per.get(b, 0) for b in site.bcts])
    print(tabulate(rows, headers=["date", "total"] + list(site.bcts)))
    return 0


def _list_with_influx(site, acc, date, tz, use_influx: bool):
    c = _client(site, acc)
    events = list_events(c, site.minio_bucket, site.code, date, tg_prefix=site.tg_prefix)
    matched, stats = {}, {}
    if use_influx and site.influx_token:
        try:
            rows = _influx_rows(site, acc, date, tz)
            matched, stats = join_events(events, rows, tz, int(site.influx.get("join_tolerance_sec", 90)))
        except Exception as e:  # Influx 가 죽어도 목록은 나오게
            print(f"[influx] 조회 실패, 판정 없이 진행: {e}", file=sys.stderr)
    return c, events, matched, stats


def cmd_list(a, st):
    site = st.site(a.site)
    bcts = _bct_arg(a.bct)
    with SiteAccess(site) as acc:
        c, events, matched, stats = _list_with_influx(site, acc, a.date, st.timezone, not a.no_influx)
    rows = []
    for ev in events:
        if bcts and ev.bct not in bcts:
            continue
        if not _in_window(ev, a.time_from, a.time_to):
            continue
        r = matched.get(ev.id)
        verdict = (r or {}).get("verdict", "")
        if a.verdict and verdict != a.verdict:
            continue
        reasons = reasons_from(r, site.thresholds)
        if a.reason and not any(a.reason in x for x in reasons):
            continue
        if a.min_hook is not None and r and r.get("hook_score", 0) < a.min_hook:
            continue
        if a.max_hook is not None and r and r.get("hook_score", 0) > a.max_hook:
            continue
        rows.append([
            ev.id, ev.time_str, verdict or "-",
            f"{r['hook_score']:.2f}" if r else "-",
            f"{r['helmet_score']:.2f}" if r else "-",
            f"{r['harness_score']:.2f}" if r else "-",
            ",".join(reasons) if reasons else "-",
            "".join(k[0] for k in sorted(ev.train)), "".join(k[0] for k in sorted(ev.tg)),
        ])
    hdr = ["event_id", "time", "verdict", "hook", "helmet", "harness", "reasons", "train", "tg"]
    if a.csv:
        import csv
        with open(a.csv, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f); w.writerow(hdr); w.writerows(rows)
        print(f"{len(rows)}건 → {a.csv}")
    else:
        print(tabulate(rows, headers=hdr))
    if stats:
        print(f"\n{len(events)}건 중 표시 {len(rows)}건 · Influx 조인 {stats['matched']}/{stats['events']}"
              + (f" · 시각차 중앙값 {stats['delta_med']:.1f}s" if stats.get("delta_med") is not None else ""))
    else:
        print(f"\n{len(events)}건 중 표시 {len(rows)}건 (Influx 미조인)")
    return 0


def cmd_check_influx(a, st):
    site = st.site(a.site)
    if not site.influx_token:
        print(f"[{site.code}] influx_token 이 secrets.local.json 에 없습니다."); return 2
    with SiteAccess(site) as acc:
        c = _client(site, acc)
        events = list_events(c, site.minio_bucket, site.code, a.date, tg_prefix=site.tg_prefix)
        rows = _influx_rows(site, acc, a.date, st.timezone)
        matched, stats = join_events(events, rows, st.timezone, int(site.influx.get("join_tolerance_sec", 90)))

    print(f"=== {site.code} {a.date} ===")
    print(f"MinIO 이벤트 {len(events)}건 · Influx 행 {len(rows)}건 · 조인 {stats['matched']}건")
    if stats.get("delta_med") is not None:
        print(f"트리거→Influx 시각차(s): min {stats['delta_min']:.1f} / med {stats['delta_med']:.1f} / max {stats['delta_max']:.1f}")
    fields = sorted({k for r in rows for k in r if k not in ("time", "gate_id", "verdict")})
    print(f"필드: {', '.join(fields) or '(없음)'}")
    have = {f: sum(1 for r in rows if r.get(f) is not None) for f in ("allowed", "hook_score", "helmet_score", "harness_score")}
    print("필수 필드 채움율: " + " · ".join(f"{k} {v}/{len(rows)}" for k, v in have.items()))
    print("사유(reasons) 필드: 없음 → 점수·임계값으로 유도 (thresholds 참고)")
    from collections import Counter
    print("verdict 분포:", dict(Counter(r.get("verdict", "") for r in rows)))
    print("\n샘플 (앞 5건):")
    sample = [[ev.id, ev.time_str, (matched.get(ev.id) or {}).get("verdict", "-"),
               (matched.get(ev.id) or {}).get("hook_score", "-"),
               ",".join(reasons_from(matched.get(ev.id), site.thresholds)) or "-"] for ev in events[:5]]
    print(tabulate(sample, headers=["event_id", "time", "verdict", "hook", "reasons(유도)"]))
    unmatched = [ev for ev in events if ev.id not in matched]
    if unmatched:
        print(f"\n조인 안 된 이벤트 {len(unmatched)}건 (앞 5): " + ", ".join(ev.id for ev in unmatched[:5]))
    return 0


def cmd_resolve(a, st):
    site = st.site(a.site)
    entries = parse_memo(Path(a.memo).read_text(encoding="utf-8"))
    dates = sorted({e.date for e in entries})
    with SiteAccess(site) as acc:
        c = _client(site, acc)
        by_date = {d: list_events(c, site.minio_bucket, site.code, d, tg_prefix=site.tg_prefix) for d in dates}
    res = resolve(entries, by_date)
    ok = [r for r in res if r.status == "OK"]
    bad = [r for r in res if r.status != "OK"]
    print(tabulate([[r.entry.date, r.entry.hhmm, r.entry.bct, r.status,
                     r.matched[0].id if len(r.matched) == 1 else " | ".join(m.time_str for m in r.matched)] for r in res],
                   headers=["date", "hhmm", "bct", "status", "event_id / 후보"]))
    print(f"\n{len(res)}건 중 매칭 {len(ok)} · 문제 {len(bad)}")
    for r in bad:
        if r.status == "MISS":
            hint = nearby(r.entry, by_date)
            print(f"  MISS  {r.entry.date} {r.entry.hhmm} {r.entry.bct}  ±10분 후보: "
                  + (", ".join(ev.time_str for ev in hint) or "없음"))
        else:
            print(f"  {r.status}  {r.entry.date} {r.entry.hhmm} {r.entry.bct}: " + ", ".join(m.id for m in r.matched))
    if a.out:
        Path(a.out).write_text("\n".join(r.matched[0].id for r in ok) + "\n", encoding="utf-8")
        print(f"매칭된 ID {len(ok)}개 → {a.out}")
    return 0 if not bad else 1


def cmd_fetch(a, st):
    site = st.site(a.site)
    roles = [r.strip() for r in (a.roles or ",".join(site.cameras)).split(",") if r.strip()]
    out_root, src = st.resolve_out_root(a.out)
    print(f"[fetch] 저장 루트 {out_root} ({src}) · roles {roles} · tg={'on' if a.tg else 'off'}", file=sys.stderr)

    ids: list[str] = []
    if a.ids_file:
        ids += [l.strip() for l in Path(a.ids_file).read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]
    if a.ids:
        ids += [x.strip() for x in a.ids.split(",") if x.strip()]

    with SiteAccess(site) as acc:
        c = _client(site, acc)
        targets: list[Event] = []
        if ids:
            wanted = {}
            for i in ids:
                s, bct, ts = parse_event_id(i)
                if s != site.code:
                    raise SystemExit(f"현장 불일치: {i} (현재 {site.code})")
                wanted.setdefault(f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}", set()).add((bct, ts))
            for d, keys in wanted.items():
                evs = list_events(c, site.minio_bucket, site.code, d, tg_prefix=site.tg_prefix)
                idx = {(e.bct, e.ts): e for e in evs}
                for k in sorted(keys):
                    if k in idx:
                        targets.append(idx[k])
                    else:
                        print(f"  없음: {site.code}-{k[0]}-{k[1]}", file=sys.stderr)
        elif a.date:
            _, events, matched, _ = _list_with_influx(site, acc, a.date, st.timezone, bool(a.verdict or a.reason))
            bcts = _bct_arg(a.bct)
            for ev in events:
                if bcts and ev.bct not in bcts:
                    continue
                if not _in_window(ev, a.time_from, a.time_to):
                    continue
                r = matched.get(ev.id)
                if a.verdict and (r or {}).get("verdict") != a.verdict:
                    continue
                if a.reason and not any(a.reason in x for x in reasons_from(r, site.thresholds)):
                    continue
                targets.append(ev)
        else:
            raise SystemExit("--ids/--ids-file 또는 DATE 를 주세요.")

        if not targets:
            print("대상 이벤트 없음"); return 1
        if a.dry_run:
            print(f"[dry-run] {len(targets)}건:"); [print(" ", e.id) for e in targets]; return 0

        def prog(i, n, r):
            print(f"  {i:4d}/{n}  {r.event_id}  ↓{len(r.downloaded)} ={len(r.skipped)} ✗{len(r.missing)}", file=sys.stderr)
        results = fetch_events(c, site.minio_bucket, targets, out_root, roles, a.tg, prog)

    by_date: dict[str, list] = {}
    for ev, r in zip(targets, results):
        by_date.setdefault(ev.date, []).append(r)
    for d, rs in by_date.items():
        p = write_fetch_log(out_root, site.code, d, rs, {"source": "ids" if ids else "filter"})
        print(f"{d}: {len(rs)}건 · 다운로드 {sum(len(r.downloaded) for r in rs)} · 건너뜀 {sum(len(r.skipped) for r in rs)} · 결손 {sum(len(r.missing) for r in rs)}  → {p.parent}")
    return 0


def cmd_user(a, st):
    from . import auth
    if a.action == "list":
        users = auth.list_users(st)
        print(f"users 파일: {auth.users_path(st)}")
        print(tabulate([[k, v.get("name", ""), v.get("updated_at", "")] for k, v in users.items()],
                       headers=["id", "name", "updated"]) if users else "(계정 없음)")
        return 0
    if a.action == "add":
        pw = a.password
        if not pw:
            import getpass
            pw = getpass.getpass(f"[{a.id}] 비밀번호: ")
            if pw != getpass.getpass("다시 입력: "):
                print("비밀번호가 서로 다릅니다."); return 2
        p = auth.set_password(st, a.id, pw, a.name)
        print(f"계정 저장: {a.id} → {p}")
        return 0
    if a.action == "del":
        ok = auth.delete_user(st, a.id)
        print("삭제됨" if ok else "그런 계정 없음"); return 0 if ok else 1
    return 2


def cmd_report(a, st):
    """기간 출입 통계 리포트: 이벤트 → 시도 세션 → BCT/일별/시간대별 집계 → CSV·차트·HTML·PDF."""
    from datetime import datetime
    from .report import build_sessions, pull_events, summarize, write_outputs
    from .report_render import html_to_pdf, make_charts, make_html

    site = st.site(a.site)
    out = Path(a.out) if a.out else (cfgmod.ROOT / "data" / "_reports" / f"{site.code}_{a.day_from.replace('-', '')}_{a.day_to.replace('-', '')}")
    out.mkdir(parents=True, exist_ok=True)
    print(f"[report] {site.name} {a.day_from} ~ {a.day_to} · gap {a.gap}s → {out}", file=sys.stderr)
    with SiteAccess(site) as acc:
        rows, quality = pull_events(site, st.timezone, a.day_from, a.day_to, acc, log=lambda m: print(m, file=sys.stderr))
    if not rows:
        print("이벤트 없음"); return 1
    sessions = build_sessions(rows, a.gap)
    summary = summarize(rows, sessions, a.gap)
    write_outputs(out, rows, sessions, summary, quality)

    # 간격 히스토그램 (부록 검증용)
    from collections import Counter, defaultdict
    by_bct = defaultdict(list)
    for r in sorted(rows, key=lambda r: (r["bct"], r["dt"])):
        by_bct[r["bct"]].append(r)
    edges = [(0, 15), (15, 30), (30, 45), (45, 60), (60, 90), (90, 120), (120, 180), (180, 300), (300, 600), (600, None)]
    gh = {"edges": [list(e) for e in edges], "after_denied": [0] * len(edges), "after_allowed": [0] * len(edges)}
    for lst in by_bct.values():
        for x, y in zip(lst, lst[1:]):
            g = (y["dt"] - x["dt"]).total_seconds()
            for i, (lo, hi) in enumerate(edges):
                if lo <= g and (hi is None or g < hi):
                    key = "after_denied" if x["verdict"] == "denied" else "after_allowed"
                    gh[key][i] += 1; break
    charts = make_charts(summary, gh, out)
    html = make_html(site.name, a.day_from, a.day_to, summary, quality, charts, out)
    pdf_ok = html_to_pdf(html, out / "report.pdf")
    o = summary["overview"]
    print(f"이벤트 {o['events']} · 세션 {o['sessions']} · 승인 {o['allowed']} · 거부 {o['denied']} · 성공률 {o['success_rate']}%")
    print(f"→ {html}" + (f"\n→ {out / 'report.pdf'}" if pdf_ok else "\n(PDF: Chrome/Edge 를 찾지 못해 생략)"))
    return 0


def cmd_models(a, st):
    """엣지노드의 탐지 모델 정보를 읽어 {저장루트}/_config/models/{SITE}.json 갱신."""
    from . import models
    site = st.site(a.site)
    root, src = st.resolve_out_root(a.out)
    info = models.refresh(st, site, root)
    rows = []
    for md5, m in info["models"].items():
        nodes = [n for n, r in info["nodes"].items() if md5 in r.values()]
        rows.append([m.get("role"), m.get("name"), m.get("base", "").split("/")[-1], (m.get("trained") or "")[:10], m.get("file"), md5[:8], ",".join(nodes)])
    print(tabulate(rows, headers=["role", "name", "base", "trained", "file", "md5", "nodes"]))
    for k, v in (info.get("errors") or {}).items():
        print(f"  실패 {k}: {v}")
    print(f"\n→ {models.models_path(root, site.code)}  ({src})")
    return 0


def cmd_sync(a, st):
    """검수 기록(session.json)의 오탐·오탐 항목에 맞춰 NAS 영상을 받거나 정리한다 (웹의 '검수 자료 전량 업데이트')."""
    from . import export
    root, src = st.resolve_out_root(a.out)
    sites = [st.site(a.site)] if a.site else list(st.sites.values())
    plans = export.plan_all(root, sites)
    print(f"[sync] 저장 루트 {root} ({src})")
    if not plans:
        print("반영할 것 없음"); return 0
    for p in plans:
        print(f"{p.site} {p.date}: 받을 영상 {sum(len(v) for v in p.download.values())} · 옮길 영상 {sum(len(v) for v in p.move.values())}"
              f" · 지울 영상 {sum(len(v) for v in p.remove.values())}")
        if a.verbose:
            for eid, roles in p.download.items():
                print(f"   + {eid} {','.join(roles)}")
            for eid, roles in p.move.items():
                print(f"   > {eid} {','.join(roles)}")
            for eid, roles in p.remove.items():
                print(f"   - {eid} {','.join(roles)}")
    if a.dry_run:
        return 0
    for p in plans:
        site = st.site(p.site)
        with SiteAccess(site) as acc:
            c = _client(site, acc) if p.download else None
            r = export.apply_plan(p, c, site.minio_bucket, site.cameras)
        print(f"{p.site} {p.date}: 받음 {r.downloaded} · 옮김 {r.moved} · 정리 {r.removed}" + (f" · 원본 없음 {', '.join(r.missing)}" if r.missing else ""))
    return 0


def _perf_sites(st, arg: str):
    return list(st.sites.values()) if arg.lower() == "all" else [st.site(arg)]


def _perf_dist_table(pool: dict, queue: list[str] | None) -> str:
    from .perf import sample_summary
    rows = []
    for x in sample_summary(pool, queue):
        hh = x["hour_hist"]
        bins = [sum(hh[h] for h in range(b, b + 4)) for b in range(0, 24, 4)]     # 0-4 · 4-8 · … · 20-24
        rows.append([x["bct"], x["sample"], f'{x["allowed"]}/{x["denied"]}', f'{x["cand_allowed"]}/{x["cand_denied"]}',
                     f'{x["days"]}/{x["cand_days"]}', f'{x["top_day"]} ({x["top_day_n"]})', " ".join(f"{b:2d}" for b in bins)])
    return tabulate(rows, headers=["bct", "표본", "승인/거부", "후보 승인/거부", "날짜/후보", "최다 날짜", "4시간대별 (0·4·8·12·16·20시)"])


def cmd_perf(a, st):
    """월간 성능 검수 표본 (review/perf.py). make 는 웹 :8502 의 '표본 만들기'와 같은 결과를 만든다."""
    import random
    from .perf import PerfStore, build_pool, collect_candidates, month_dir, summarize
    root, src = st.resolve_out_root(a.out)
    print(f"[perf] 저장 루트 {root} ({src})", file=sys.stderr)
    if a.action == "make":
        for site in _perf_sites(st, a.site):
            if PerfStore.exists(root, site.code, a.month) and not a.force:
                print(f"{site.code} {a.month}: 이미 표본이 있습니다 ({month_dir(root, site.code, a.month)}). 다시 만들려면 --force (채점 기록도 지워짐)")
                continue
            site.require_secrets()
            until = date.fromisoformat(a.until) if a.until else None
            with SiteAccess(site) as acc:
                rows, stats = collect_candidates(site, acc, a.month, st.timezone, until=until,
                                                 progress=lambda i, n, d, k: print(f"\r  {d} 이벤트 {k:5d}건  ({i}/{n})", end="", file=sys.stderr))
            print(file=sys.stderr)
            if not rows:
                print(f"{site.code} {a.month}: 판정 정보가 있는 이벤트가 없습니다"); continue
            seed = a.seed or random.SystemRandom().randrange(1, 2**31)
            pool = build_pool(site, a.month, rows, stats, a.per_bct, seed=seed, by=a.by)
            model = a.model if a.model is not None else _model_label(st, site, root)
            store = PerfStore.create(root, pool, model)
            print(f"{site.code} {a.month}: 이벤트 {stats['events']} · 조인 {stats['joined']} · 후보 {stats['eligible']} → 표본 {len(store.queue)}건 "
                  f"(BCT 당 {a.per_bct}, 시드 {seed}, 모델 '{model}')\n→ {store.dir}")
            print(_perf_dist_table(pool, store.queue)); print()
        return 0
    if a.action == "show":
        for site in _perf_sites(st, a.site):
            if not PerfStore.exists(root, site.code, a.month):
                print(f"{site.code} {a.month}: 표본 없음"); continue
            store = PerfStore.open(root, site.code, a.month)
            pr = store.progress()["total"]
            print(f"{site.code} {a.month}: 표본 {pr['target']} · 채점 {pr['done']} (유효 {pr['valid']} · 제외 {pr['excluded']}) · 남음 {pr['pending']}"
                  f" · 시드 {store.pool['seed']} · 모델 '{store.data.get('model', '')}'")
            print(_perf_dist_table(store.pool, store.queue)); print()
        return 0
    if a.action == "extend":
        for site in _perf_sites(st, a.site):
            if not PerfStore.exists(root, site.code, a.month):
                print(f"{site.code} {a.month}: 표본 없음"); continue
            store = PerfStore.open(root, site.code, a.month)
            old = store.pool["per_bct"]
            if a.new_days:
                since = date.fromisoformat(store.candidates_until()) + timedelta(days=1)
                until = date.fromisoformat(a.until) if a.until else None
                site.require_secrets()
                with SiteAccess(site) as acc:
                    rows, stats = collect_candidates(site, acc, a.month, st.timezone, until=until, since=since,
                                                     progress=lambda i, n, d, k: print(f"\r  {d} 이벤트 {k:5d}건  ({i}/{n})", end="", file=sys.stderr))
                print(file=sys.stderr)
                if not stats["days"]:
                    print(f"{site.code} {a.month}: {since} 이후 날짜가 없습니다 (후보는 {store.candidates_until()} 까지)"); continue
                added = store.extend_new_days(rows, stats, a.per_bct)
                print(f"{site.code} {a.month}: 새 날짜 {since} ~ {stats['until']} 후보 {len(rows)}건 이어 붙임")
            else:
                added = store.extend(a.per_bct)
            print(f"{site.code} {a.month}: BCT 당 {old} → {a.per_bct} · 추가 {sum(v['allowed'] + v['denied'] for v in added.values())}건 "
                  "(" + " · ".join(f"{b} +{v['allowed']}/{v['denied']}" for b, v in added.items()) + ")")
            print(_perf_dist_table(store.pool, store.queue)); print()
        return 0
    codes = None if a.site.lower() == "all" else [st.site(a.site).code]
    out_default = Path(cfgmod.ROOT) / "data" / "_reports" / f"perf_{a.month}" / (codes[0] if codes else "")
    if a.action == "combined":
        from . import perf_combined
        out = Path(a.out_dir) if a.out_dir else out_default
        html, pdf, summary = perf_combined.build(st, root, a.month, out, codes)
        for sec in summary["sections"]:
            o = sec["overview"]
            print(f"{sec['name']:8} 표본 {o['n']:5} · 출입 판정 정확도 {o['accuracy']}% (CI {o['ci']}) · 부당 거부 {o['wrong_deny']} · 부당 승인 {o['wrong_allow']}")
        print(f"→ {html}" + (f"{chr(10)}→ {pdf}" if pdf else f"{chr(10)}  (PDF 는 Chrome/Edge 가 있을 때만)"))
        return 0
    if a.action == "retrain":
        from . import perf_combined
        out = Path(a.out_dir) if a.out_dir else out_default
        pj, pi, sm = perf_combined.build_retrain_list(st, root, a.month, out, codes)
        print(f"오탐·미탐 이벤트 {sm['total_events']}건 · 받을 클립 {sm['total_clips_to_fetch']}개")
        for code, v in sm["by_site"].items():
            print(f"  {code:8} {v['events']:3}건 (오탐 {v['fp_events']} · 미탐 {v['fn_events']})")
        print("  " + " · ".join(f"{k} 오탐 {v['fp']}/미탐 {v['fn']}" for k, v in sm["by_class"].items()))
        print(f"→ {pj}{chr(10)}→ {pi}")
        return 0
    if a.action == "report":
        from .perf import compare, graded_rows, list_months
        from .perf_render import build_report
        site = st.site(a.site)
        if not PerfStore.exists(root, site.code, a.month):
            raise SystemExit(f"{site.code} {a.month}: 표본 없음")
        store = PerfStore.open(root, site.code, a.month)
        s = summarize(store)
        base = None
        if a.base:
            base = summarize(PerfStore.open(root, site.code, a.base)) if PerfStore.exists(root, site.code, a.base) else None
        out = Path(a.out_dir) if a.out_dir else store.dir / "report"
        html, pdf = build_report(s, compare(s, base), graded_rows(store), out)
        o = s["overview"]
        print(f"{site.code} {a.month}: 채점 {o['n']}건 · 출입 판정 정확도 {o['accuracy']}% · 부당 거부 {o['wrong_deny']} · 부당 승인 {o['wrong_allow']}"
              + ("" if s["complete"] else f"  (진행 중: 남음 {s['progress']['pending']})"))
        print(f"→ {html}" + (f"\n→ {pdf}" if pdf else "\n  (PDF 는 Chrome/Edge 가 있을 때만)"))
        return 0
    return 1


def _model_label(st, site, root) -> str:
    """저장된 모델 정보 파일이 있으면 그 이름 (웹 헤더와 같은 값), 없으면 빈 문자열."""
    from . import models
    return models.label(models.load(root, site.code))


# ── argparse ─────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m review", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="설정 디렉터리 (기본 config/, 또는 BCT_REVIEW_CONFIG)")
    sp = p.add_subparsers(dest="cmd", required=True)

    sp.add_parser("sites").set_defaults(fn=cmd_sites)

    q = sp.add_parser("days"); q.add_argument("site"); q.add_argument("--month"); q.set_defaults(fn=cmd_days)

    q = sp.add_parser("list"); q.add_argument("site"); q.add_argument("date")
    q.add_argument("--bct", help="bct7,bct8 또는 7,8"); q.add_argument("--verdict", choices=["allowed", "denied"])
    q.add_argument("--reason", help="사유 부분 문자열 (예: 안전고리)")
    q.add_argument("--from", dest="time_from", help="HH:MM"); q.add_argument("--to", dest="time_to", help="HH:MM")
    q.add_argument("--min-hook", type=float); q.add_argument("--max-hook", type=float)
    q.add_argument("--no-influx", action="store_true"); q.add_argument("--csv")
    q.set_defaults(fn=cmd_list)

    q = sp.add_parser("check-influx"); q.add_argument("site"); q.add_argument("date"); q.set_defaults(fn=cmd_check_influx)

    q = sp.add_parser("resolve"); q.add_argument("site"); q.add_argument("memo"); q.add_argument("--out", help="매칭된 ID 목록 파일")
    q.set_defaults(fn=cmd_resolve)

    q = sp.add_parser("fetch"); q.add_argument("site"); q.add_argument("date", nargs="?")
    q.add_argument("--ids"); q.add_argument("--ids-file")
    q.add_argument("--bct"); q.add_argument("--verdict", choices=["allowed", "denied"]); q.add_argument("--reason")
    q.add_argument("--from", dest="time_from"); q.add_argument("--to", dest="time_to")
    q.add_argument("--roles", help="hook,ppe (기본: 현장 cameras)"); q.add_argument("--tg", action="store_true", help="검수용(박스) 영상도")
    q.add_argument("--out", help="저장 루트 (기본: NAS → 로컬 폴백)"); q.add_argument("--dry-run", action="store_true")
    q.set_defaults(fn=cmd_fetch)

    q = sp.add_parser("report", help="기간 출입 통계 리포트 (세션·BCT·일별·사유, CSV/HTML/PDF)")
    q.add_argument("site"); q.add_argument("day_from", help="YYYY-MM-DD"); q.add_argument("day_to", help="YYYY-MM-DD")
    q.add_argument("--gap", type=int, default=300, help="재시도로 묶는 최대 간격(초). 기본 300 (거부 뒤 5분 안에 다시 오면 같은 시도)")
    q.add_argument("--out", help="출력 폴더 (기본 data/_reports/{site}_{from}_{to})")
    q.set_defaults(fn=cmd_report)

    q = sp.add_parser("models", help="엣지노드 탐지 모델 정보 갱신 (SSH)")
    q.add_argument("site"); q.add_argument("--out", help="저장 루트 (기본: NAS → 로컬 폴백)")
    q.set_defaults(fn=cmd_models)

    q = sp.add_parser("sync", help="오탐 영상 NAS 반영 — 오탐 항목에 맞는 카메라만 받고 나머지는 정리")
    q.add_argument("site", nargs="?", help="생략하면 모든 현장"); q.add_argument("--out", help="저장 루트 (기본: NAS → 로컬 폴백)")
    q.add_argument("--dry-run", action="store_true"); q.add_argument("-v", "--verbose", action="store_true")
    q.set_defaults(fn=cmd_sync)

    q = sp.add_parser("perf", help="월간 성능 검수 표본 (make|show|report) — 채점은 웹 :8502")
    q.add_argument("action", choices=["make", "show", "extend", "report", "combined", "retrain"]); q.add_argument("site", help="현장 코드 또는 all")
    q.add_argument("month", help="YYYY-MM")
    q.add_argument("--per-bct", type=int, default=200, help="BCT 당 표본 수 (기본 200 = 승인 100 · 거부 100). extend: 늘릴 목표")
    q.add_argument("--seed", type=int, help="재현용 시드 (생략 시 무작위)")
    q.add_argument("--model", help="모델 버전 표시 (생략 시 저장된 모델 정보)")
    q.add_argument("--by", default="cli", help="표본 생성자 (기본 cli)")
    q.add_argument("--force", action="store_true", help="이미 있는 표본을 지우고 다시 만든다 (채점 기록도 지워짐)")
    q.add_argument("--until", help="make · extend --new-days: 이 날짜(YYYY-MM-DD)까지의 이벤트만 후보로 (기본 오늘)")
    q.add_argument("--new-days", action="store_true",
                   help="extend: 기존 후보 다음 날짜부터 새 후보를 이어 붙이고 늘어난 몫은 새 날짜에서만 뽑는다 (월 중간에 make 했을 때)")
    q.add_argument("--base", help="report: 비교 기준 월 (YYYY-MM)")
    q.add_argument("--out", help="저장 루트 (기본: NAS → 로컬 폴백)"); q.add_argument("--out-dir", help="report: 출력 폴더 (기본 {표본}/report)")
    q.set_defaults(fn=cmd_perf)

    q = sp.add_parser("user", help="웹 로그인 계정 관리 (add|list|del)")
    q.add_argument("action", choices=["add", "list", "del"]); q.add_argument("id", nargs="?")
    q.add_argument("--name", help="표시 이름"); q.add_argument("--password", help="비대화식 입력 (생략 시 프롬프트)")
    q.set_defaults(fn=cmd_user)
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    st = cfgmod.load(a.config)
    return a.fn(a, st)
