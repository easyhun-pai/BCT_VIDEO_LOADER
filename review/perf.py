"""월간 성능 검수 — BCT 당 N건(기본 100) 랜덤 표본을 사람이 클래스별로 채점해 정확도·오탐율을 낸다.

저장 (NAS 저장 루트 아래, 오탐 검수와 섞이지 않게 _perf/):
    {root}/_perf/{site}/{yyyy-mm}/pool.json     표본 후보 전체 (한 번 만들고 고정). BCT 별로 시드 셔플된 순서
    {root}/_perf/{site}/{yyyy-mm}/review.json   검수 대기열 · 채점 · 되돌리기 이력 (누를 때마다 원자적 저장)
    {root}/_perf/{site}/{yyyy-mm}/report/       리포트 산출물 (HTML · PDF · CSV · summary.json)

표본 규칙 (층화, 2026-09-27)
  · 후보 = 그 달 이벤트 중 판정(Influx)이 조인되고 세 클래스 점수가 모두 있으며 영상이 있는 것.
  · BCT 별 N건을 **승인/거부 반반**으로 뽑는다 (N=100 → 승인 50 · 거부 50). 한쪽이 모자라면 그쪽은 전부 넣고
    나머지를 다른 쪽에서 채운다 (예: 단양처럼 승인이 적은 BCT 는 승인 전부 + 거부로 보충). 후보가 N건 미만이면 전부.
  · 승인/거부 각각 안에서는 **일자 → 시간대(2시간 단위)** 라운드로빈으로 고른다: 모든 날짜를 한 바퀴 돌며 하나씩,
    한 날짜 안에서는 시간대를 번갈아. 특정 날짜·시간대에 쏠리지 않는다 (건수가 많은 날도 같은 몫).
  · 순서는 시드로 고정. 후보 목록(pool.json)의 BCT 별 순서 = [승인 표본][거부 표본][보충 순서(승인·거부 번갈아)].
  · '제외'(판단 불가: 사람 안 보임·영상 깨짐 등)로 채점하면 같은 BCT·**같은 판정(승인/거부)** 의 다음 후보로 자동 보충
    (그 판정의 후보가 다 떨어지면 다른 판정에서). → 표본은 시드와 제외 기록만으로 재현된다.

채점 (클래스별)
  · 모델 판정: 클래스 점수 ≥ 현장 임계값이면 ⭕(착용/체결), 아니면 ❌. 출입 판정은 Influx verdict.
  · 검수자는 모델 판정이 틀린 클래스만 표시한다. 표시 안 한 클래스는 모델이 맞은 것.
  · 실제 = 모델 판정을 틀린 클래스만 뒤집은 것. 실제 출입 = 세 클래스 모두 실제 ⭕ 이면 승인.
  · 오탐 = 모델 ❌ · 실제 ⭕ (착용했는데 미착용으로 잡음, 부당 거부의 원인)
    미탐 = 모델 ⭕ · 실제 ❌ (미착용인데 착용으로 잡음, 부당 승인의 원인)
"""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

CLASS_KEYS = ("helmet", "harness", "hook")
CLASS_KO = {"helmet": "안전모", "harness": "하네스", "hook": "안전고리"}
DEFAULT_PER_BCT = 200                         # 2026-10 부터 BCT 당 200 (이전 100)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _write_text_atomic(p: Path, text: str, tries: int = 6) -> None:
    """임시 파일에 쓰고 교체. SMB 에서는 다른 PC 가 그 파일을 여는 순간 교체가 거부(WinError 5)될 수 있어 잠깐 뒤 다시 한다."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    delay = 0.2
    for i in range(tries):
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(delay); delay = min(delay * 2, 2.0)


def _atomic_write(p: Path, data: dict, compact: bool = False) -> None:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(data, ensure_ascii=False, indent=1)
    _write_text_atomic(p, text)


class _BgWriter:
    """파일 하나를 뒤에서 쓰는 저장기. 쌓인 것 중 최신 내용만 쓴다.
    NAS(SMB) 쓰기가 0.2~9초로 들쭉날쭉해 채점 저장(P)이 그만큼 멈췄다 (2026-11-30). 화면은 기다리지 않고,
    다음에 디스크를 다시 읽기 전(refresh)이나 동기 저장 전에 flush() 로 앞 쓰기가 끝났는지 확인한다."""

    def __init__(self, p: Path):
        self.p = p
        self.cv = threading.Condition()
        self.pending: str | None = None
        self.busy = False
        self.failed: str | None = None
        self.error: Exception | None = None

    def submit(self, text: str) -> None:
        with self.cv:
            self.pending, self.failed = text, None
            if not self.busy:
                self.busy = True
                threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            with self.cv:
                text, self.pending = self.pending, None
                if text is None:
                    self.busy = False; self.cv.notify_all(); return
            try:
                _write_text_atomic(self.p, text)
                err = None
            except Exception as e:                      # 실패한 내용은 남겨 두고 flush 가 다시 쓴다
                err = e
            with self.cv:
                self.error = err
                if err is not None and self.pending is None:
                    self.failed = text

    def flush(self, timeout: float = 120.0) -> None:
        """앞 쓰기가 끝날 때까지 기다리고, 실패해 남은 것이 있으면 여기서 다시 쓴다 (또 실패하면 예외)."""
        with self.cv:
            self.cv.wait_for(lambda: not self.busy, timeout=timeout)
            text, self.failed = self.failed, None
        if text is not None:
            _write_text_atomic(self.p, text)


_WRITERS: dict[str, _BgWriter] = {}
_WRITERS_GUARD = threading.Lock()


def _writer(p: Path) -> _BgWriter:
    with _WRITERS_GUARD:
        return _WRITERS.setdefault(str(p), _BgWriter(p))


def _bct_key(b: str) -> int:
    return int(b[3:]) if b.startswith("bct") and b[3:].isdigit() else 999


def month_dir(root: Path, site_code: str, month: str) -> Path:
    return Path(root) / "_perf" / site_code / month


def month_days(month: str, until: date | None = None) -> list[str]:
    y, m = int(month[:4]), int(month[5:7])
    last = date(y, m, monthrange(y, m)[1])
    if until and until < last:
        last = until
    d, out = date(y, m, 1), []
    while d <= last:
        out.append(d.isoformat()); d += timedelta(days=1)
    return out


# ══════════════════════════════════════════════════════════════════════════
# 후보 수집 (MinIO 이벤트 × Influx 판정)
# ══════════════════════════════════════════════════════════════════════════
def collect_candidates(site, acc, month: str, tz: str, progress=None, until: date | None = None,
                       since: date | None = None) -> tuple[list[dict], dict]:
    """그 달 표본 후보 행 목록과 수집 통계. progress(i, n, day, n_events) 로 진행 알림.
    until: 이 날짜까지만 후보로 (월 중간에 먼저 표본을 만들 때). 기본은 오늘까지.
    since: 이 날짜부터 (extend --new-days 가 기존 후보 뒤의 날짜만 모을 때)."""
    from .catalog import list_events, minio_client
    from .influx import join_events, query_day

    c = minio_client(acc.minio_endpoint, site.minio_access, site.minio_secret, site.minio_secure)
    inf = site.influx
    days = month_days(month, until=min(until, date.today()) if until else date.today())
    if since:
        days = [d for d in days if d >= since.isoformat()]
    rows, stats = [], {"days": len(days), "events": 0, "joined": 0, "eligible": 0, "until": days[-1] if days else ""}
    for i, ds in enumerate(days, 1):
        evs = list_events(c, site.minio_bucket, site.code, ds, tg_prefix=site.tg_prefix)
        matched = {}
        if evs:
            irows = query_day(acc.influx_url, site.influx_token, inf.get("org", "mithril"), inf.get("bucket", "gate_events"),
                              inf.get("measurement", "gate_event"), ds, tz)
            matched, _ = join_events(evs, irows, tz, int(inf.get("join_tolerance_sec", 90)))
        stats["events"] += len(evs); stats["joined"] += len(matched)
        for ev in evs:
            r = matched.get(ev.id)
            if not r or r.get("verdict") not in ("allowed", "denied"):
                continue
            scores = {k: r.get(f"{k}_score") for k in CLASS_KEYS}
            if any(v is None for v in scores.values()) or not (ev.tg or ev.train):
                continue
            rows.append({"id": ev.id, "bct": ev.bct, "ts": ev.ts, "verdict": r["verdict"],
                         **{k: round(float(v), 4) for k, v in scores.items()},
                         "tg": sorted(ev.tg), "train": sorted(ev.train)})
        if progress:
            progress(i, len(days), ds, len(evs))
    stats["eligible"] = len(rows)
    return rows, stats


HOUR_BIN = 2                                  # 시간대 층: 2시간 단위 (0-2시, 2-4시, …)


def _day_of(r: dict) -> str:
    return r["ts"][:8]


def _hour_bin(r: dict) -> int:
    return int(r["ts"][9:11]) // HOUR_BIN


def _round_robin(rows: list[dict], keys: list, rng: random.Random) -> list[dict]:
    """rows 를 keys[0] 로 묶고 묶음을 번갈아 하나씩 꺼낸 순서로 펼친다. 각 묶음 안은 keys[1:] 로 재귀.
    → 결과의 앞쪽 k 개는 keys 기준으로 가능한 한 고르게 퍼져 있다 (일자 → 시간대)."""
    if not keys:
        rows = list(rows); rng.shuffle(rows); return rows
    groups: dict = {}
    for r in rows:
        groups.setdefault(keys[0](r), []).append(r)
    seqs = [_round_robin(g, keys[1:], rng) for g in groups.values()]
    rng.shuffle(seqs)
    out, pos = [], [0] * len(seqs)
    while len(out) < len(rows):
        for i, sq in enumerate(seqs):
            if pos[i] < len(sq):
                out.append(sq[pos[i]]); pos[i] += 1
    return out


def _split_target(n_allowed: int, n_denied: int, n: int) -> tuple[int, int]:
    """N 을 승인/거부 반반으로, 모자라는 쪽은 전부 넣고 나머지를 다른 쪽에서."""
    na = min(n_allowed, n // 2)
    nd = min(n_denied, n - na)
    na = min(n_allowed, n - nd)
    return na, nd


def _cap_need(need: dict[str, int], total: int) -> dict[str, int]:
    """판정별 추가 몫의 합이 BCT 목표까지 남은 수(total)를 넘지 않게 큰 쪽부터 줄인다.
    (제외 보충으로 한쪽이 이미 목표를 넘어 있으면 반반 몫의 합이 남은 수보다 커질 수 있다)"""
    need = dict(need)
    while sum(need.values()) > max(0, total):
        k = max(need, key=need.get)
        need[k] -= 1
    return need


def stratified_order(rows: list[dict], n: int, rng: random.Random) -> tuple[list[dict], dict]:
    """한 BCT 의 후보를 [승인 표본][거부 표본][보충 순서] 로 정렬. (순서, 층 정보) 반환."""
    allowed = _round_robin([r for r in rows if r["verdict"] == "allowed"], [_day_of, _hour_bin], rng)
    denied = _round_robin([r for r in rows if r["verdict"] == "denied"], [_day_of, _hour_bin], rng)
    na, nd = _split_target(len(allowed), len(denied), n)
    head = allowed[:na] + denied[:nd]
    ta, td = allowed[na:], denied[nd:]
    tail = [x for pair in zip(ta, td) for x in pair] + ta[max(0, len(td)):] + td[max(0, len(ta)):]
    ordered = head + tail
    assert len(ordered) == len(rows)
    return ordered, {"allowed": na, "denied": nd, "cand_allowed": len(allowed), "cand_denied": len(denied),
                     "days": len({_day_of(r) for r in head}), "cand_days": len({_day_of(r) for r in rows})}


def build_pool(site, month: str, rows: list[dict], stats: dict, per_bct: int, seed: int, by: str) -> dict:
    by_bct: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: (r["bct"], r["ts"])):
        by_bct.setdefault(r["bct"], []).append(r)
    rng = random.Random(seed)
    strata: dict[str, dict] = {}
    for bct in sorted(by_bct, key=_bct_key):
        by_bct[bct], strata[bct] = stratified_order(by_bct[bct], per_bct, rng)
    return {
        "site": site.code, "site_name": site.name, "month": month, "seed": seed, "per_bct": per_bct,
        "sampling": {"method": "stratified", "verdict_split": "half", "order": ["day", f"hour/{HOUR_BIN}h"], "strata": strata},
        "thresholds": {f"{k}_score": site.thresholds.get(f"{k}_score", 0.5) for k in CLASS_KEYS},
        "tg_prefix": site.tg_prefix, "created_at": _now(), "created_by": by, "stats": stats,
        "bcts": {b: by_bct[b] for b in sorted(by_bct, key=_bct_key)},
    }


def sample_summary(pool: dict, queue_ids: list[str] | None = None) -> list[dict]:
    """BCT 별 표본 분포 (승인/거부 · 날짜 수 · 최다 날짜 비중 · 시간대 수) — 치우침 점검용."""
    n = int(pool["per_bct"])
    out = []
    for bct, rows in pool["bcts"].items():
        picked = [r for r in rows if r["id"] in set(queue_ids)] if queue_ids is not None else rows[:n]
        days: dict[str, int] = {}
        hours: dict[int, int] = {}
        for r in picked:
            days[_day_of(r)] = days.get(_day_of(r), 0) + 1
            hours[int(r["ts"][9:11])] = hours.get(int(r["ts"][9:11]), 0) + 1
        top_day = max(days.items(), key=lambda kv: kv[1]) if days else ("", 0)
        out.append({"bct": bct, "sample": len(picked), "candidates": len(rows),
                    "allowed": sum(1 for r in picked if r["verdict"] == "allowed"),
                    "denied": sum(1 for r in picked if r["verdict"] == "denied"),
                    "cand_allowed": sum(1 for r in rows if r["verdict"] == "allowed"),
                    "cand_denied": sum(1 for r in rows if r["verdict"] == "denied"),
                    "days": len(days), "cand_days": len({_day_of(r) for r in rows}),
                    "top_day": f"{top_day[0][4:6]}/{top_day[0][6:8]}" if top_day[0] else "", "top_day_n": top_day[1],
                    "hours": len(hours), "hour_hist": {h: hours.get(h, 0) for h in range(24)}})
    return out


# ══════════════════════════════════════════════════════════════════════════
# 저장소
# ══════════════════════════════════════════════════════════════════════════
@dataclass
class PerfStore:
    dir: Path
    pool: dict
    data: dict

    # ── 열기 · 만들기 ──
    @classmethod
    def exists(cls, root: Path, site_code: str, month: str) -> bool:
        d = month_dir(root, site_code, month)
        return (d / "pool.json").exists() and (d / "review.json").exists()

    @classmethod
    def open(cls, root: Path, site_code: str, month: str) -> "PerfStore":
        d = month_dir(root, site_code, month)
        pool = json.loads((d / "pool.json").read_text(encoding="utf-8"))
        data = json.loads((d / "review.json").read_text(encoding="utf-8"))
        data.setdefault("judgments", {}); data.setdefault("history", []); data.setdefault("model", "")
        return cls(d, pool, data)

    @classmethod
    def create(cls, root: Path, pool: dict, model: str = "") -> "PerfStore":
        d = month_dir(root, pool["site"], pool["month"])
        n = int(pool["per_bct"])
        queue = [r for rows in pool["bcts"].values() for r in rows[:n]]
        queue.sort(key=lambda r: (r["ts"], _bct_key(r["bct"])))          # 검수는 시간순 (BCT 가 섞여 나온다)
        data = {"site": pool["site"], "month": pool["month"], "model": model, "created_at": _now(), "updated_at": _now(),
                "queue": [r["id"] for r in queue], "judgments": {}, "history": [], "reviewers": []}
        _atomic_write(d / "pool.json", pool, compact=True)       # 한 달 후보 수만 건 — 한 번 쓰고 읽기만 하므로 압축
        s = cls(d, pool, data)
        s.save()
        return s

    def save(self, background: bool = False) -> None:
        """review.json 저장. background=True 면 화면을 막지 않고 뒤에서 쓴다 (채점 P · 되돌리기 Z).
        CLI 처럼 곧 끝나는 프로세스나 드문 저장은 기본(동기)으로 — 앞서 뒤에서 쓰던 것을 먼저 끝내고 쓴다."""
        self.data["updated_at"] = _now()
        # 월 목록 화면이 큰 pool.json 을 열지 않고도 상태를 보이게 요약을 같이 적어 둔다
        tot = self.progress()["total"]
        self.data["status"] = {**tot, "accuracy": _verdict_block(graded_rows(self))["accuracy"]}
        text = json.dumps(self.data, ensure_ascii=False, indent=1)
        w = _writer(self.dir / "review.json")
        if background:
            w.submit(text)
        else:
            w.flush()
            _write_text_atomic(self.dir / "review.json", text)

    def flush(self) -> None:
        """뒤에서 쓰던 저장이 끝날 때까지 기다린다."""
        _writer(self.dir / "review.json").flush()

    def refresh(self) -> None:
        """다른 검수자가 같은 달을 같이 채점할 수 있으므로, 쓰기 직전에 디스크의 최신 review.json 을 다시 읽는다.
        이 PC 가 뒤에서 쓰던 저장이 있으면 그게 끝난 뒤에 읽는다 (안 그러면 방금 채점이 덮여 사라진다)."""
        self.flush()
        try:
            data = json.loads((self.dir / "review.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        data.setdefault("judgments", {}); data.setdefault("history", []); data.setdefault("model", "")
        self.data = data

    @staticmethod
    def read_status(root: Path, site_code: str, month: str) -> dict | None:
        try:
            d = json.loads((month_dir(root, site_code, month) / "review.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return {**(d.get("status") or {}), "model": d.get("model", "")}

    # ── 조회 ──
    @property
    def rows(self) -> dict[str, dict]:
        if not hasattr(self, "_rows"):
            self._rows = {r["id"]: r for rows in self.pool["bcts"].values() for r in rows}
        return self._rows

    @property
    def queue(self) -> list[str]:
        return self.data["queue"]

    def judgment(self, eid: str) -> dict | None:
        return self.data["judgments"].get(eid)

    def thresholds(self) -> dict:
        return self.pool["thresholds"]

    def pred(self, row: dict) -> dict[str, bool]:
        """클래스별 모델 판정 (True = ⭕ 착용/체결)."""
        th = self.thresholds()
        return {k: row[k] >= th.get(f"{k}_score", 0.5) for k in CLASS_KEYS}

    def note_reviewer(self, by: str, ip: str = "") -> None:
        if any(r.get("by") == by and r.get("ip") == ip for r in self.data.get("reviewers", [])):
            return
        self.refresh()
        self.data.setdefault("reviewers", []).append({"by": by, "ip": ip, "at": _now()})
        self.save()

    def set_model(self, model: str) -> None:
        if model != self.data.get("model", ""):
            self.refresh(); self.data["model"] = model; self.save()

    def first_pending_index(self, ids: list[str]) -> int:
        """이어하기: 목록에서 첫 미채점 위치 (없으면 0)."""
        return next((i for i, e in enumerate(ids) if not self.judgment(e)), 0)

    def progress(self) -> dict:
        """전체·BCT 별 진행: 목표(target) · 채점(done) · 유효(valid) · 제외(excluded) · 대기(pending)."""
        n = int(self.pool["per_bct"])
        per = {}
        for bct, rows in self.pool["bcts"].items():
            per[bct] = {"target": min(n, len(rows)), "candidates": len(rows), "done": 0, "valid": 0, "excluded": 0, "pending": 0}
        for eid in self.queue:
            b = self.rows[eid]["bct"]; j = self.judgment(eid)
            if not j:
                per[b]["pending"] += 1
            else:
                per[b]["done"] += 1
                per[b]["excluded" if j.get("excluded") else "valid"] += 1
        tot = {k: sum(v[k] for v in per.values()) for k in ("target", "candidates", "done", "valid", "excluded", "pending")}
        return {"total": tot, "per_bct": per}

    # ── 채점 ──
    def _next_candidate(self, bct: str, verdict: str | None = None) -> str | None:
        """같은 BCT 의 아직 대기열에 없는 다음 후보. 층화 표본이면 같은 판정(승인/거부)을 먼저 찾고, 없으면 아무거나."""
        inq = set(self.queue)
        rest = [r for r in self.pool["bcts"].get(bct, []) if r["id"] not in inq]
        if verdict and self.pool.get("sampling"):
            same = next((r["id"] for r in rest if r["verdict"] == verdict), None)
            if same:
                return same
        return rest[0]["id"] if rest else None

    def commit(self, batch: dict[str, dict], by: str, ip: str = "") -> list[str]:
        """batch = {event_id: {"wrong": [class...], "excluded": bool}}. 새로 제외된 이벤트마다 같은 BCT 에서 보충.

        되돌리기는 묶음 단위. 반환: 이번에 보충으로 대기열 끝에 붙은 이벤트 ID.
        """
        if not batch:
            return []
        self.refresh()
        now, added, prev = _now(), [], {}
        for eid, v in batch.items():
            wrong = [k for k in CLASS_KEYS if k in (v.get("wrong") or [])]
            excluded = bool(v.get("excluded"))
            old = self.judgment(eid)
            prev[eid] = old
            self.data["judgments"][eid] = {"wrong": [] if excluded else wrong, "excluded": excluded, "at": now, "by": by, "ip": ip}
            if excluded and not (old and old.get("excluded")):
                nid = self._next_candidate(self.rows[eid]["bct"], self.rows[eid].get("verdict"))
                if nid:
                    self.queue.append(nid); added.append(nid)
        self.data["history"].append({"ids": list(batch), "prev": prev, "added": added, "at": now})
        self.save(background=True)
        return added

    def extend(self, per_bct: int) -> dict[str, dict]:
        """채점한 표본은 그대로 두고 BCT 당 목표를 per_bct 로 늘린다. 반환: BCT 별 추가 건수 {allowed, denied}.

        목표를 새 N 으로 다시 반반 나누고, 대기열에 있는 유효(제외 아님) 건을 뺀 만큼 pool 순서대로 판정별로 더한다.
        pool 순서가 층화 라운드로빈이므로 추가분도 일자 → 시간대로 고르게 이어진다. 한쪽 후보가 모자라면 다른 쪽에서.
        """
        self.refresh()
        old = int(self.pool["per_bct"])
        if per_bct <= old:
            raise ValueError(f"지금 목표 {old} 보다 커야 합니다")
        inq = set(self.queue)
        added: dict[str, dict] = {}
        new_ids = []
        for bct, rows in self.pool["bcts"].items():
            live = [self.rows[e] for e in self.queue if self.rows[e]["bct"] == bct and not (self.judgment(e) or {}).get("excluded")]
            ca = sum(1 for r in rows if r["verdict"] == "allowed")
            ta, td = _split_target(ca, len(rows) - ca, per_bct)
            need = _cap_need({"allowed": max(0, ta - sum(1 for r in live if r["verdict"] == "allowed")),
                              "denied": max(0, td - sum(1 for r in live if r["verdict"] == "denied"))}, per_bct - len(live))
            rest = [r for r in rows if r["id"] not in inq]
            pick = [r for v, k in need.items() for r in [x for x in rest if x["verdict"] == v][:k]]
            short = sum(need.values()) - len(pick)              # 제외로 후보를 써서 한쪽이 모자라면 다른 쪽에서
            if short > 0:
                got = {r["id"] for r in pick}
                pick += [r for r in rest if r["id"] not in got][:short]
            added[bct] = {"allowed": sum(1 for r in pick if r["verdict"] == "allowed"),
                          "denied": sum(1 for r in pick if r["verdict"] == "denied")}
            new_ids += pick
        new_ids.sort(key=lambda r: (r["ts"], _bct_key(r["bct"])))
        self.queue.extend(r["id"] for r in new_ids)
        self.pool["per_bct"] = per_bct
        self.pool.setdefault("extended", []).append({"from": old, "to": per_bct, "at": _now(), "added": added})
        _atomic_write(self.dir / "pool.json", self.pool, compact=True)
        self.save()
        return added

    def candidates_until(self) -> str:
        """지금 pool 후보가 어느 날짜까지 모였는지 (YYYY-MM-DD). 예전 pool 은 후보 중 마지막 이벤트 날짜."""
        u = (self.pool.get("stats") or {}).get("until")
        if u:
            return u
        last = max((r["ts"][:8] for rows in self.pool["bcts"].values() for r in rows), default="")
        return f"{last[:4]}-{last[4:6]}-{last[6:8]}" if last else ""

    def extend_new_days(self, new_rows: list[dict], new_stats: dict, per_bct: int) -> dict[str, dict]:
        """월 중간에 만든 표본에 그 뒤 날짜의 후보를 이어 붙이고, 늘어난 몫은 새 날짜에서만 뽑는다. 채점은 그대로.

        BCT 마다: 새 후보를 같은 층화(일자 → 2시간, 승인/거부 반반)로 정렬해 pool 끝에 붙이고,
        목표(per_bct, 전체 후보 기준 반반)에서 대기열의 유효 건을 뺀 만큼 새 후보에서 판정별로 고른다.
        새 후보가 모자라면 새 후보의 다른 판정, 그래도 모자라면 기존 후보의 남은 순서에서.
        """
        self.refresh()
        old = int(self.pool["per_bct"])
        if per_bct <= old:
            raise ValueError(f"지금 목표 {old} 보다 커야 합니다")
        known = set(self.rows)
        new_rows = [r for r in new_rows if r["id"] not in known]
        rng = random.Random(f"{self.pool['seed']}-{new_stats.get('until', '')}")
        inq = set(self.queue)
        added: dict[str, dict] = {}
        picked_all = []
        by_bct: dict[str, list[dict]] = {}
        for r in sorted(new_rows, key=lambda r: (r["bct"], r["ts"])):
            by_bct.setdefault(r["bct"], []).append(r)
        for bct in sorted(set(self.pool["bcts"]) | set(by_bct), key=_bct_key):
            old_rows = self.pool["bcts"].setdefault(bct, [])
            nrows, _ = stratified_order(by_bct.get(bct, []), per_bct - old, rng)
            live = [self.rows[e] for e in self.queue if self.rows[e]["bct"] == bct and not (self.judgment(e) or {}).get("excluded")]
            allr = old_rows + nrows
            ca = sum(1 for r in allr if r["verdict"] == "allowed")
            ta, td = _split_target(ca, len(allr) - ca, per_bct)
            need = _cap_need({"allowed": max(0, ta - sum(1 for r in live if r["verdict"] == "allowed")),
                              "denied": max(0, td - sum(1 for r in live if r["verdict"] == "denied"))}, per_bct - len(live))
            pick = [r for v, k in need.items() for r in [x for x in nrows if x["verdict"] == v][:k]]
            short = sum(need.values()) - len(pick)
            if short > 0:
                got = {r["id"] for r in pick}
                pick += [r for r in nrows if r["id"] not in got][:short]
            short = sum(need.values()) - len(pick)
            if short > 0:                                       # 새 날짜 후보로도 모자라면 기존 후보의 남은 순서에서
                pick += [r for r in old_rows if r["id"] not in inq][:short]
            # 새 후보 중 이번에 뽑힌 것을 앞으로 (pool 순서 = [표본][보충 순서] 규칙 유지)
            got = {r["id"] for r in pick}
            self.pool["bcts"][bct] = old_rows + [r for r in nrows if r["id"] in got] + [r for r in nrows if r["id"] not in got]
            added[bct] = {"allowed": sum(1 for r in pick if r["verdict"] == "allowed"),
                          "denied": sum(1 for r in pick if r["verdict"] == "denied"),
                          "new_candidates": len(nrows)}
            picked_all += pick
        picked_all.sort(key=lambda r: (r["ts"], _bct_key(r["bct"])))
        self.queue.extend(r["id"] for r in picked_all)
        st = self.pool.setdefault("stats", {})
        for k in ("days", "events", "joined", "eligible"):
            st[k] = int(st.get(k, 0)) + int(new_stats.get(k, 0))
        st["until"] = new_stats.get("until") or st.get("until", "")
        self.pool["per_bct"] = per_bct
        self.pool.setdefault("extended", []).append({"from": old, "to": per_bct, "at": _now(), "added": added,
                                                      "new_days": new_stats.get("days", 0), "until": st["until"]})
        if hasattr(self, "_rows"):
            del self._rows
        _atomic_write(self.dir / "pool.json", self.pool, compact=True)
        self.save()
        return added

    def undo(self) -> list[str]:
        """마지막 묶음을 되돌린다: 이전 채점으로 복원, 보충된 이벤트 중 아직 채점 안 된 것은 대기열에서 뺀다."""
        self.refresh()
        hist = self.data["history"]
        if not hist:
            return []
        h = hist.pop()
        for eid in h.get("ids", []):
            old = (h.get("prev") or {}).get(eid)
            if old:
                self.data["judgments"][eid] = old
            else:
                self.data["judgments"].pop(eid, None)
        for nid in h.get("added", []):
            if nid not in self.data["judgments"] and nid in self.queue:
                self.queue.remove(nid)
        self.save(background=True)
        return list(h.get("ids", []))


def list_months(root: Path, site_code: str) -> list[str]:
    d = Path(root) / "_perf" / site_code
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir() and (p / "review.json").exists())


# ══════════════════════════════════════════════════════════════════════════
# 집계
# ══════════════════════════════════════════════════════════════════════════
def _rate(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    """이항 비율 95% 신뢰구간 (Wilson, %)."""
    if not n:
        return None
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round(100 * max(0.0, c - h), 1), round(100 * min(1.0, c + h), 1)


def graded_rows(store: PerfStore) -> list[dict]:
    """채점된(제외 아님) 이벤트마다 모델·실제 판정을 펼친 행."""
    out = []
    for eid in store.queue:
        j = store.judgment(eid)
        if not j or j.get("excluded"):
            continue
        r = store.rows[eid]
        pred = store.pred(r)
        wrong = set(j.get("wrong") or [])
        gt = {k: (not pred[k]) if k in wrong else pred[k] for k in CLASS_KEYS}
        sys_allow = r["verdict"] == "allowed"
        gt_allow = all(gt.values())
        out.append({
            "event_id": eid, "bct": r["bct"], "date": f"{r['ts'][0:4]}-{r['ts'][4:6]}-{r['ts'][6:8]}",
            "time": f"{r['ts'][9:11]}:{r['ts'][11:13]}:{r['ts'][13:15]}",
            "verdict": r["verdict"], "gt_verdict": "allowed" if gt_allow else "denied",
            "verdict_ok": sys_allow == gt_allow, "all_ok": not wrong,
            **{f"{k}_score": r[k] for k in CLASS_KEYS},
            **{f"{k}_pred": pred[k] for k in CLASS_KEYS}, **{f"{k}_gt": gt[k] for k in CLASS_KEYS},
            "wrong": [k for k in CLASS_KEYS if k in wrong], "by": j.get("by", ""), "at": j.get("at", ""),
        })
    return out


def _verdict_block(rows: list[dict]) -> dict:
    n = len(rows)
    ok = sum(1 for r in rows if r["verdict_ok"])
    sys_deny = [r for r in rows if r["verdict"] == "denied"]
    sys_allow = [r for r in rows if r["verdict"] == "allowed"]
    wrong_deny = sum(1 for r in sys_deny if r["gt_verdict"] == "allowed")       # 부당 거부 (출입 오탐)
    wrong_allow = sum(1 for r in sys_allow if r["gt_verdict"] == "denied")      # 부당 승인 (출입 미탐)
    return {
        "n": n, "correct": ok, "accuracy": _rate(ok, n), "ci": wilson(ok, n),
        "all_ok": sum(1 for r in rows if r["all_ok"]), "all_ok_rate": _rate(sum(1 for r in rows if r["all_ok"]), n),
        "sys_denied": len(sys_deny), "sys_allowed": len(sys_allow),
        "wrong_deny": wrong_deny, "wrong_deny_rate": _rate(wrong_deny, len(sys_deny)),
        "wrong_allow": wrong_allow, "wrong_allow_rate": _rate(wrong_allow, len(sys_allow)),
        "gt_denied": sum(1 for r in rows if r["gt_verdict"] == "denied"),
    }


def _class_block(rows: list[dict], k: str) -> dict:
    n = len(rows)
    pred_x = [r for r in rows if not r[f"{k}_pred"]]
    pred_o = [r for r in rows if r[f"{k}_pred"]]
    fp = sum(1 for r in pred_x if r[f"{k}_gt"])            # 오탐: 모델 ❌, 실제 ⭕
    fn = sum(1 for r in pred_o if not r[f"{k}_gt"])        # 미탐: 모델 ⭕, 실제 ❌
    ok = n - fp - fn
    return {"class": k, "name": CLASS_KO[k], "n": n, "correct": ok, "accuracy": _rate(ok, n),
            "pred_x": len(pred_x), "fp": fp, "fp_rate": _rate(fp, len(pred_x)),
            "pred_o": len(pred_o), "fn": fn, "fn_rate": _rate(fn, len(pred_o)),
            "gt_x": sum(1 for r in rows if not r[f"{k}_gt"])}


def summarize(store: PerfStore) -> dict:
    rows = graded_rows(store)
    prog = store.progress()
    overview = _verdict_block(rows)

    per_bct = []
    for bct in sorted(store.pool["bcts"], key=_bct_key):
        br = [r for r in rows if r["bct"] == bct]
        pb = prog["per_bct"][bct]
        per_bct.append({"bct": bct, **_verdict_block(br), "target": pb["target"], "excluded": pb["excluded"],
                        "pending": pb["pending"], "candidates": pb["candidates"],
                        "classes": {k: _class_block(br, k) for k in CLASS_KEYS}})

    per_class = [_class_block(rows, k) for k in CLASS_KEYS]

    # 이용량 가중 정확도: BCT 표본은 같은 수(100)라 단순 합산은 BCT 를 동일 가중한다. 실제 이벤트 비중으로 다시 가중한 값.
    cand = {b: len(v) for b, v in store.pool["bcts"].items()}
    tot_c = sum(cand[b["bct"]] for b in per_bct if b["accuracy"] is not None)
    weighted = round(sum(b["accuracy"] * cand[b["bct"]] for b in per_bct if b["accuracy"] is not None) / tot_c, 1) if tot_c else None

    errors = [r for r in rows if not r["all_ok"]]
    errors.sort(key=lambda r: (_bct_key(r["bct"]), r["date"], r["time"]))
    excluded = [{"event_id": eid, "bct": store.rows[eid]["bct"], "by": store.judgment(eid).get("by", "")}
                for eid in store.queue if (store.judgment(eid) or {}).get("excluded")]

    return {
        "site": store.pool["site"], "site_name": store.pool.get("site_name", store.pool["site"]), "month": store.pool["month"],
        "model": store.data.get("model", ""), "seed": store.pool["seed"], "per_bct_target": store.pool["per_bct"],
        "thresholds": store.pool["thresholds"], "pool_stats": store.pool.get("stats", {}), "pool_created_at": store.pool.get("created_at", ""),
        "sampling": store.pool.get("sampling"), "sample_dist": sample_summary(store.pool, store.queue),
        "progress": prog["total"], "complete": prog["total"]["pending"] == 0,
        "overview": {**overview, "weighted_accuracy": weighted},
        "per_bct": per_bct, "per_class": per_class,
        "errors": errors, "excluded": excluded,
        "reviewers": sorted({r["by"] for r in rows if r["by"]}),
    }


def compare(cur: dict, base: dict | None) -> dict | None:
    """개선 비교: 기준(이전 달·이전 모델) 대비 지표 변화. 기준이 없으면 None. 값은 %p 차이."""
    if not base:
        return None

    def d(a, b):
        return None if a is None or b is None else round(a - b, 1)

    co, bo = cur["overview"], base["overview"]
    metrics = [("출입 판정 정확도", co["accuracy"], bo["accuracy"], True),
               ("전 항목 정답률", co["all_ok_rate"], bo["all_ok_rate"], True),
               ("부당 거부율", co["wrong_deny_rate"], bo["wrong_deny_rate"], False),
               ("부당 승인율", co["wrong_allow_rate"], bo["wrong_allow_rate"], False)]
    for c, b in zip(cur["per_class"], base["per_class"]):
        metrics.append((f"{c['name']} 오탐율", c["fp_rate"], b["fp_rate"], False))
        metrics.append((f"{c['name']} 미탐율", c["fn_rate"], b["fn_rate"], False))
    bb = {b["bct"]: b for b in base["per_bct"]}
    per_bct = [{"bct": b["bct"], "cur": b["accuracy"], "base": (bb.get(b["bct"]) or {}).get("accuracy"),
                "delta": d(b["accuracy"], (bb.get(b["bct"]) or {}).get("accuracy"))} for b in cur["per_bct"]]
    return {"base_month": base["month"], "base_model": base.get("model", ""), "cur_model": cur.get("model", ""),
            "metrics": [{"name": n, "cur": a, "base": b, "delta": d(a, b), "higher_better": hb} for n, a, b, hb in metrics],
            "per_bct": per_bct}
