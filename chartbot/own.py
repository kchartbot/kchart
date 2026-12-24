from html import unescape as html_unescape
import os
import os as _os
import base64
import dataclasses
import glob
import json
import logging
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from chartbot import predtable
from chartbot.fetch import SPECS, Chart, Row
from chartbot.history import HRow, SongHistory
from chartbot.render import body_text, post_title, render_html, render_png

log = logging.getLogger("chartbot.own")

KEYS = ("own_combo", "own_top100", "own_users", "own_hot5", "own_melon5", "own_predict")


def _rec():
    import recorder
    return recorder


def _arts(x):
    return ", ".join(a["ARTISTNAME"] for a in (x or {}).get("ARTISTLIST", []))


def _int(v):
    try:
        n = int(v)
        return n if n > 0 else None
    except Exception:
        return None


class Own:
    def __init__(self, out, live=None, gaisum=None):
        self.out = Path(out)
        self.dir = self.out / "own"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.live = Path(live) if live else None
        self.gaisum = Path(gaisum) if gaisum else None
        self.rec = _rec()
        self.rec.DATA = self.dir
        self.cache = {}
        self.now = datetime.now()
        self._live_pulled = 0.0

    def refresh_live(self):
        """실행이 길어지면 시작할 때 받은 livedata 사본이 오래돼서(예: 23시 순위 빈칸) 표를 만들기 직전에 새로 받는다. 실패하면 있는 사본을 그대로 쓴다"""
        if not self.live or time.time() - self._live_pulled < 60:
            return
        self._live_pulled = time.time()
        import subprocess

        try:
            run = lambda *a: subprocess.run(["git", "-C", str(self.live), *a], capture_output=True, text=True, timeout=60, check=True)
            run("fetch", "-q", "--depth=1", "origin", "livedata")
            run("reset", "-q", "--hard", "FETCH_HEAD")
            log.info("livedata 새로 받음 (%.1f초)", time.time() - self._live_pulled)
        except Exception as e:
            log.warning("livedata 새로 받기 실패, 기존 사본 사용: %s", (getattr(e, "stderr", "") or str(e)).strip()[:200])

    def get(self, name, max_age=3.0):
        c = self.cache.get(name)
        if c and time.monotonic() - c[0] < max_age:
            return c[1]
        url, params = self.rec.RAW[name]
        o = self.rec.raw_get(url, params)
        d = self.dir / "raw" / name
        self.rec.save(d / f"{self.now:%Y%m%d-%H%M}.json", o)
        for f in sorted(d.glob("*.json"))[:-40]:
            f.unlink(missing_ok=True)
        self.cache[name] = (time.monotonic(), o)
        return o

    def covers(self, hourly, ids=None):
        self.rec.covers_small(hourly)

    def images(self, items):
        out = {}
        for x in items:
            f = self.dir / "raw" / "covers_s" / f"{x.get('ALBUMID')}.jpg"
            if f.exists():
                out[str(x["ALBUMID"])] = "data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode()
        return out

    WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

    def web_top100(self):
        import re
        import urllib.request
        req = urllib.request.Request("https://www.melon.com/chart/index.htm", headers={"User-Agent": self.WEB_UA, "Accept-Language": "ko-KR,ko;q=0.9"})
        last = self.__dict__.get("_web_fail", 0.0)
        if time.monotonic() - last < 30:
            raise TimeoutError("멜론 페이지 받기 실패 직후라 잠시 쉼")
        h = None
        for i in range(3):
            try:
                h = urllib.request.urlopen(req, timeout=10).read().decode("utf-8")
                break
            except Exception as e:
                err = e
        if h is None:
            self._web_fail = time.monotonic()
            raise err
        hour = re.search(r'<span class="hour">(\d\d:\d\d)</span>', h)
        rows = []
        for tr in re.findall(r'<tr[^>]*data-song-no="\d+".*?</tr>', h, re.S):
            rk = re.search(r'<span class="rank ?">(\d+)</span>', tr)
            nm = re.search(r'class="ellipsis rank01">.*?<a[^>]*>(.*?)</a>', tr, re.S)
            ar = re.search(r'class="ellipsis rank02">\s*(.*?)<span class="checkEllipsis"', tr, re.S)
            al = re.search(r'albumId=(\d+)', tr)
            im = re.search(r'<img[^>]*src="([^"]+)"', tr)
            ch = re.search(r'class="rank_wrap"', tr) and re.search(r'<span title="([^"]*)" class="rank_wrap"', tr)
            if not (rk and nm):
                continue
            rank = int(rk.group(1))
            t = ch.group(1) if ch else ""
            n = re.search(r"(\d+)", t)
            if "상승" in t and n:
                prev = rank + int(n.group(1))
            elif "하락" in t and n:
                prev = rank - int(n.group(1))
            elif "동일" in t:
                prev = rank
            else:
                prev = None
            artists = re.sub(r"<[^>]+>", "", ar.group(1)) if ar else ""
            sid = re.search(r'data-song-no="(\d+)"', tr)
            rows.append({"rank": rank, "cur": prev, "name": html_unescape(nm.group(1).strip()), "artists": html_unescape(artists.strip()),
                         "image": al.group(1) if al else str(rank), "url": im.group(1) if im else "", "sid": sid.group(1) if sid else ""})
        return (hour.group(1) if hour else None), rows

    def web_images(self, rows):
        import urllib.request
        from concurrent.futures import ThreadPoolExecutor

        def one(r):
            if not r["url"]:
                return r["image"], None
            try:
                u = r["url"].replace("/resize/120/", "/resize/160/")
                req = urllib.request.Request(u, headers={"User-Agent": self.WEB_UA, "Referer": "https://www.melon.com/"})
                return r["image"], "data:image/jpeg;base64," + base64.b64encode(urllib.request.urlopen(req, timeout=15).read()).decode()
            except Exception:
                return r["image"], None
        with ThreadPoolExecutor(16) as ex:
            return {k: v for k, v in ex.map(one, rows) if v}

    LOGOS = {"melon": "https://cdnimg.melon.co.kr/resource/mobile40/cds/common/image/mobile_apple_180x180.png"}

    def logo(self, plat):
        import urllib.request
        cache = self.__dict__.setdefault("_logos", {})
        if plat not in cache:
            try:
                b = urllib.request.urlopen(urllib.request.Request(self.LOGOS[plat], headers={"User-Agent": self.WEB_UA}), timeout=15).read()
                cache[plat] = predtable.mark("data:image/png;base64," + base64.b64encode(b).decode(), None, 30)
            except Exception:
                log.warning("아이콘을 받지 못함: %s", plat)
                return None
        return cache[plat]

    def top100(self, now, state):
        if now.minute >= 45 and not _os.environ.get("OWN_LATE"):
            return None
        stamp = f"{now:%Y%m%d%H}00"
        if state.get("own_top100") == stamp:
            return None
        try:
            if getattr(self, "forced", False):
                raise RuntimeError("시각 지정 게시: 기록된 순위 사용")
            hour, rows = self.web_top100()
        except Exception as e:
            # 멜론 페이지가 계속 안 받아지면(정시 +8분 이후) 기록해 둔 정시 순위로 대신 만든다 (앨범 이미지는 빠짐)
            if now.minute < 8 or not self.live:
                raise
            self.refresh_live()
            f = self.live / "top100" / f"{now:%Y%m%d-%H}00.json"
            if not f.exists():
                raise
            log.warning("멜론 페이지를 못 받아 기록된 순위로 대신 만듭니다: %s", str(e)[:80])
            lr = json.load(open(f, encoding="utf-8"))["rows"]
            hour, rows = f"{now:%H}:00", [{"rank": r["rank"], "cur": r.get("previous"), "name": r["name"], "artists": r.get("artists", ""),
                                            "image": str(r["rank"]), "url": "", "sid": ""} for r in lr]
        if hour != f"{now:%H}:00" or len(rows) < 100:
            return None
        # 정각 직후엔 페이지의 시각 표시만 먼저 바뀌고 순위는 이전 시간 것일 수 있다 -> 직전 시간 순위와 곡 순서까지 같으면 갱신 전으로 보고 다음에 다시 시도
        if self.live:
            self.refresh_live()
            prev = self.live / "top100" / f"{now - timedelta(hours=1):%Y%m%d-%H}00.json"
            try:
                if prev.exists() and [r["name"] for r in rows] == [r["name"] for r in json.load(open(prev, encoding="utf-8"))["rows"]]:
                    log.warning("TOP100 순위가 아직 이전 시간과 같음 (멜론 페이지 갱신 전), 다시 시도")
                    return None
            except Exception as e:
                log.warning("직전 시간 순위 비교 실패, 그대로 진행: %s", e)
        title = f"{now:%Y.%m.%d} {now:%H}:00 멜론 TOP100 순위표"
        html = predtable.page(title, rows, self.web_images(rows), logo=self.logo("melon"))
        return self.job("own_top100", stamp, f"[{now:%H}:00] 멜론 TOP100 순위표", "", html, 1.5)

    def combo(self, now, state):
        """순위표 + 이용자수 추이를 글 하나(이미지 두 장)로. 이용자수가 늦으면 정시 +16분부터는 순위표만 먼저 올린다"""
        if now.minute >= 45 and not _os.environ.get("OWN_LATE"):
            return None
        stamp = f"{now:%Y%m%d%H}00"
        if state.get("own_combo") == stamp:
            return None
        a = self.top100(now, {})
        if not a:
            return None
        try:
            if getattr(self, "forced", False):
                raise RuntimeError("시각 지정 게시: 이용자수 생략")
            b = self.users(now, {})
        except Exception as e:
            # 멜론이 안 받아져서 이용자수를 못 만들면 예외로 글 전체가 막히지 않게, 없는 것으로 보고 +16분부터는 순위표만 올린다
            log.warning("이용자수 추이를 못 만듦: %s", str(e)[:80])
            b = None
        if not b and now.minute < 16:
            return None
        title = f"[{now:%H}:00] 멜론 탑100 순위표 / 이용자수 추이"
        pngs = ([b["png"]] if b else []) + [a["png"]]  # 이용자수 이미지가 먼저 (순위표가 훨씬 길어서)
        return {"key": "own_combo", "stamp": stamp, "title": title, "body": b["body"] if b else "", "png": pngs[0], "pngs": pngs}

    def predict(self, now, state):
        if now.minute < 50 or now.minute % 10 >= 6:
            return None
        slot = now.minute // 10 * 10
        stamp = f"{now:%Y%m%d%H}{slot:02d}"
        if state.get("own_predict") == stamp:
            return None
        hour, web = self.web_top100()
        if hour != f"{now:%H}:00" or len(web) < 100 or not all(w["sid"] for w in web):
            return None
        items = [{"SONGID": w["sid"], "SONGNAME": w["name"], "ARTISTS": w["artists"], "ALBUMID": w["image"], "WEB": w} for w in web]
        url, base = self.rec.REPORT
        first = self.rec.report_lite(self.rec.raw_get(url, {**base, "songId": items[0]["SONGID"]}), items[0]["SONGID"])
        if first.get("recent") != f"{now:%H}:{slot:02d}":
            return None
        from concurrent.futures import ThreadPoolExecutor

        def one(x):
            try:
                o = self.rec.raw_get(url, {**base, "songId": str(x["SONGID"])})
                return x, self.rec.report_lite(o, str(x["SONGID"]))
            except Exception as e:
                log.warning("예측 수집 실패 %s %s", x.get("SONGID"), type(e).__name__)
                return x, None

        got = {}
        todo = list(items)
        with ThreadPoolExecutor(16) as ex:
            for attempt in range(4):
                if not todo:
                    break
                if attempt:
                    time.sleep(2)
                for x, r in ex.map(one, todo):
                    if _int((r or {}).get("predicted")):
                        got[x["SONGID"]] = (x, r)
                todo = [x for x in todo if x["SONGID"] not in got]
        by = {}
        for x, r in got.values():
            by.setdefault(_int(r.get("predicted")), []).append((x, r))
        if len(by) < 50:
            log.warning("예측 값이 너무 적어 건너뜀 (%d)", len(by))
            return None
        rows = []
        for k in range(1, 101):
            c = by.get(k)
            if not c:
                rows.append({"rank": k, "unknown": True})
                continue
            x, r = sorted(c, key=lambda z: _int(z[1].get("rank")) or 999)[0]
            rows.append({"rank": k, "cur": _int(r.get("rank")) or x["WEB"]["rank"], "name": x["SONGNAME"], "artists": x["ARTISTS"], "image": x["ALBUMID"]})
        title = f"{now:%Y.%m.%d} {now:%H}:{slot:02d} 멜론 TOP100 순위 예측"
        html = predtable.page(title, rows, self.web_images(web), logo=self.logo("melon"))
        return self.job("own_predict", stamp, f"[{now:%H}:{slot:02d}] 멜론 TOP100 순위 예측", "", html, 1.5)

    def five_hours(self):
        import derive
        derive.five(self.dir)
        derive.melon5(self.dir)
        hours = {}
        for f in sorted((self.dir / "derived" / "five").glob("*.json")):
            hours[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        m5 = {}
        for f in sorted((self.dir / "derived" / "melon5").glob("*.json")):
            x = json.loads(f.read_text(encoding="utf-8"))
            m5[f.stem] = {sid: {"name": s["name"], "vals": {int(l[3:]): v for l, v in s["vals"].items()}} for sid, s in x["songs"].items()}
        return hours, m5

    def five(self, now, state, kind):
        key = "own_hot5" if kind == "hot" else "own_melon5"
        name = "five" if kind == "hot" else "fivetop"
        m = now.minute // 5 * 5
        if m == 0:
            return None
        stamp = f"{now:%Y%m%d%H}{m:02d}"
        if state.get(key) == stamp:
            return None
        self.get(name)
        hours, m5 = self.five_hours()
        hk = f"{now:%Y%m%d}-{now:%H}00"
        if kind == "hot":
            labs = {int(l[3:]) for s in (hours.get(hk) or {"songs": {}})["songs"].values() for l in s["hot"]}
        else:
            labs = {mm for e in (m5.get(hk) or {}).values() for mm in e["vals"]}
        if m not in labs:
            return None
        ms = list(range(0, m + 1, 5))
        items = []
        if kind == "hot":
            for s in (hours.get(hk) or {"songs": {}})["songs"].values():
                if s["hot"].get(f"{now:%H}:{m:02d}") is None:
                    continue
                items.append((s["name"], [s["hot"].get(f"{now:%H}:{x:02d}") or 0.0 for x in ms]))
            n, spec = 5, "melon_hot100_five"
        else:
            items = [(e["name"], [e["vals"].get(x) or 0.0 for x in ms]) for e in (m5.get(hk) or {}).values() if m in e["vals"]]
            n, spec = 3, "melon_five"
        items.sort(key=lambda z: -z[1][-1])
        rows = []
        for i, (nm, vs) in enumerate(items[:n]):
            vals = [None] * 13
            for j, v in enumerate(vs):
                vals[j] = v
            rows.append(Row(rank=i + 1, previous=None, name=nm, artists="", album="", image="", values=vals))
        chart = Chart(dataclasses.replace(SPECS[spec], source="direct"), now.replace(minute=0, second=0, microsecond=0), rows)
        return self.job(key, stamp, post_title(chart), self.body(chart), render_html(chart), 2.0, chart)

    def users(self, now, state):
        if now.minute >= 45 and not _os.environ.get("OWN_LATE"):
            return None
        stamp = f"{now:%Y%m%d%H}00"
        if state.get("own_users") == stamp:
            return None
        ht = self.get("hourtop")["response"]
        # 멜론은 새벽 1시~7시에 실시간 차트를 멈춘다: RANKHOUR 가 "01:00" 으로 고정되지만 이용자수는 매시 :05 쯤 새 값으로 바뀐다
        frozen = ht["RANKHOUR"][:2] == "01" and 2 <= now.hour <= 7
        if ht["RANKHOUR"][:2] != f"{now:%H}" and not frozen:
            return None
        got = {str(g["SONGID"]): (g.get("CHARTSTATIC") or {}).get("SUMMCNT") for g in ht.get("GRAPHDATALIST") or []}
        if frozen:
            if now.minute < 6 or len([v for v in got.values() if v]) < 3:
                return None
            ph = (now - timedelta(hours=1)).strftime("%Y%m%d-%H")
            pf = sorted(f for d in ([self.live] if self.live else []) + [self.dir]
                        for f in glob.glob(str(d / "raw/hourtop" / f"{ph}*.json")) if int(Path(f).stem[11:13]) >= 6)
            if pf:
                try:
                    old = {str(g["SONGID"]): (g.get("CHARTSTATIC") or {}).get("SUMMCNT") for g in json.load(open(pf[-1]))["response"]["GRAPHDATALIST"]}
                    if old == got:
                        return None  # 아직 이번 시간 값으로 안 바뀜
                except Exception:
                    pass
        elif len([v for v in got.values() if v]) < 3 and now.minute < 16:
            return None
        hourly = self.get("hourly")
        self.refresh_live()
        end = now.replace(minute=0, second=0, microsecond=0)
        cnt, gai, rt, t100 = {}, {}, {}, {}
        files = sorted(glob.glob(str(self.dir / "raw/hourtop/*.json")))
        if self.live:
            files = sorted(glob.glob(str(self.live / "raw/hourtop/*.json"))) + files
        for f in files:
            try:
                r = json.load(open(f))["response"]
                key = r["RANKDAY"].replace(".", "") + "-" + r["RANKHOUR"][:2] + "00"
                st = Path(f).stem  # 받은 시각 YYYYMMDD-HHMM
                if r["RANKHOUR"][:2] == "01" and 2 <= int(st[9:11]) <= 7:  # 새벽 고정 시간대는 받은 시각의 시로 기록
                    if int(st[11:13]) < 6:
                        continue
                    key = st[:11] + "00"
                for g in r["GRAPHDATALIST"]:
                    v = g["CHARTSTATIC"]["SUMMCNT"]
                    if v:
                        cnt[(key, str(g["SONGID"]))] = v
            except Exception:
                continue
        if self.gaisum:
            for f in glob.glob(str(self.gaisum / "*.json")):
                x = json.load(open(f))
                for r in x["rows"]:
                    gai[(x["hour"], str(r["sid"]))] = r["count"]
        if self.live:
            for f in glob.glob(str(self.live / "derived/realtime/*.json")):
                x = json.load(open(f))
                for r in x["rows"]:
                    rt[(x["hour"], str(r["id"]))] = r["rank"]
            for f in glob.glob(str(self.live / "top100/*.json")):
                x = json.load(open(f))
                for r in x["rows"]:
                    t100[(x["time"], r["name"])] = r["rank"]
        items = hourly["response"]["CHARTLIST"]
        hk = f"{end:%Y%m%d-%H}00"
        for x in items:
            rt[(hk, str(x["SONGID"]))] = _int(x["CURRANK"])
        try:
            hg = self.get("hourgraph")["response"]
            ex = hg["ENTCHARTXCATE"]
            for g in hg["GRAPHDATALIST"]:
                for i, e in enumerate(g.get("ENTGRAPHDATA", [])):
                    t = end.replace(hour=int(ex[i][:2]))
                    if t > end:
                        t -= timedelta(days=1)
                    if e.get("RANK"):
                        t100[(t.strftime("%Y%m%d-%H00"), g["GRAPHCHARTINFO"]["SONGNAME"])] = int(e["RANK"])
        except Exception:
            log.warning("T100 수집 실패")
        top = items[:3]
        self.rec.covers([ht])
        cov = {}
        for g in ht["GRAPHDATALIST"]:
            f = self.dir / "raw" / "covers" / f"{g['GRAPHCHARTINFO']['ALBUMID']}.jpg"
            if f.exists():
                cov[str(g["SONGID"])] = "data:image/jpeg;base64," + base64.b64encode(f.read_bytes()).decode()
        hist, rows = [], []
        for x in top:
            sid = str(x["SONGID"])
            hr = []
            first = (end - timedelta(hours=24)).strftime("%Y%m%d-%H00")
            older = [(k, v) for src in (cnt, gai) for (k, i), v in src.items() if i == sid and v and k < first]
            prev = max(older)[1] if older else None  # 창 이전에 마지막으로 알던 값
            for i in range(24, -1, -1):
                t = end - timedelta(hours=i)
                key = t.strftime("%Y%m%d-%H00")
                c = cnt.get((key, sid)) or gai.get((key, sid))
                hr.append(HRow(time=t, rank=rt.get((key, sid)), t100=t100.get((key, x["SONGNAME"])), count=c, diff=(c - prev) if (c and prev) else None))
                if c:
                    prev = c  # 값이 비던 시간은 건너뛰고 마지막으로 알던 값과 비교한다
            cs = [h.count for h in hr if h.count] + [v for (k, i), v in cnt.items() if i == sid and v] + [v for (k, i), v in gai.items() if i == sid and v]
            seed = 0
            try:
                import os
                pj = os.environ.get("PEAKS_JSON")
                if pj and Path(pj).exists():
                    for r in (json.load(open(pj)).get(sid) or {}).get("records", []):
                        if r.get("type") == "PEAK_COUNT":
                            seed = max(seed, int(r.get("score") or 0))
            except Exception:
                log.warning("역대 최고값 읽기 실패")
            peak = max(cs + [seed]) if (cs or seed) else None
            hist.append(SongHistory(sid=sid, name=x["SONGNAME"], artists=_arts(x), album="", image=cov.get(sid, ""), peak=peak, rows=hr))
            rows.append(Row(rank=_int(x["CURRANK"]), previous=_int(x.get("PASTRANK")), name=x["SONGNAME"], artists=_arts(x), album="", image="", sid=sid))
        chart = Chart(SPECS["melon_24h_count"], end, rows, history=hist)
        return self.job("own_users", stamp, post_title(chart), self.body(chart), render_html(chart, {v: v for v in cov.values()}), 1.6, chart)

    def body(self, chart):
        t = body_text(chart)
        c = chart.spec.credit
        return t[: -len(c)].rstrip() if c and t.endswith(c) else t

    def job(self, key, stamp, title, body, html, scale, chart=None):
        png = self.out / f"{key}_{stamp}.png"
        (self.out / f"{key}_{stamp}.html").write_text(html, encoding="utf-8")
        render_png(html, png, scale)
        return {"key": key, "stamp": stamp, "title": title, "body": body, "png": png}

    def jobs(self, now, state, enabled=None):
        at = _os.environ.get("OWN_AT", "").strip()
        if at:
            # 밀린 글 수동 게시: OWN_AT="20,21" 처럼 오늘(한국시간) 시각을 지정하면 그 시각의 기록된 순위로 순위표 글만 만든다
            self.forced = True
            done = self.__dict__.setdefault("_at_done", set())
            for h in [x for x in at.split(",") if x.strip().isdigit()]:
                n = now.replace(hour=int(h), minute=30, second=0, microsecond=0)
                if n in done:
                    continue
                self.now = n
                try:
                    j = self.combo(n, {})
                except Exception:
                    log.exception("own 지정 시각 차트 준비 실패")
                    continue
                done.add(n)
                if j:
                    yield j
            return
        self.now = now
        fns = (("own_combo", lambda: self.combo(now, state)), ("own_predict", lambda: self.predict(now, state)),
               ("own_hot5", lambda: self.five(now, state, "hot")), ("own_melon5", lambda: self.five(now, state, "mel")),
               ("own_top100", lambda: self.top100(now, state)), ("own_users", lambda: self.users(now, state)))
        for key, fn in fns:
            if enabled is not None and key not in enabled:
                continue
            try:
                j = fn()
            except Exception:
                log.exception("own 차트 준비 실패")
                continue
            if j:
                yield j
