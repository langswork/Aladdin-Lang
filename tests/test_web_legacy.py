"""2026-09-18 Web 层审查遗留项(L1/L2/L5/L6/L7/L8/L9/L10/L11)的回归测试。

约定(与 test_hardening 一致):读接口可以打真实库,写路径一律不碰真实库 ——
涉及落库的用例要么把 web 层的 get_db 换成临时库,要么构造会被参数校验挡住的
非法请求(校验在写库之前返回)。
"""

import json
import re

import pytest
from fastapi.testclient import TestClient

from mini_aladdin import db as db_mod
from mini_aladdin.config import load_config
from mini_aladdin.web.main import app

SELF = "688256"   # 股票池内标的(算力芯片),模板渲染用例的主角
PEER = "688041"   # 同赛道可比公司

# 模板会解引用到的明细结构:缺任何一个键,Jinja 在迭代/格式化时就抛
# UndefinedError 让整页变 500,而用例要断言的是财务列与参考价,不是模板容错。
_DETAIL_KEYS = ("revenue_yoy", "profit_yoy", "gross_margin",
                "rd_intensity", "ocf_to_profit", "debt_ratio")


def _detail(last_close: float | None = None) -> dict:
    d = {
        "available": {"fundamental": True, "technical": True, "risk": True,
                      "policy": True, "sentiment": True},
        "fundamental_detail": {"detail": {k: {"value": 1.0, "sub_score": 50.0, "filled": False}
                                         for k in _DETAIL_KEYS}},
        "technical_detail": {"detail": {}, "notes": []},
        "risk_detail": {"detail": {}, "notes": []},
        "policy_detail": {"gain": 0, "loss": 0, "hits": [], "method": ""},
        "sentiment_detail": {},
        "used_weights": {},
    }
    if last_close is not None:
        d["last_close"] = last_close
    return d


_HOLDING = json.dumps({"label": "中线", "reason": "", "drivers": None,
                       "exit_rules": [], "review_days": 20}, ensure_ascii=False)


@pytest.fixture
def web_db(tmp_path, monkeypatch):
    """建一个临时库并把 web 层的 get_db 指过去(渲染类用例不写真实库)。"""
    path = tmp_path / "web.db"
    db_mod.init_db(path)
    monkeypatch.setattr("mini_aladdin.web.main.get_db", lambda: db_mod.get_db(path))
    return path


def _exec(path, sql, params=()):
    with db_mod.get_db(path) as conn:
        conn.execute(sql, params)
        conn.commit()


def _seed_stock(path, code, name, sector):
    _exec(path, "INSERT OR REPLACE INTO stocks(code,name,sector) VALUES(?,?,?)",
          (code, name, sector))


def _seed_score(path, code, trade_date, detail, composite=70.0, signal="观察"):
    _exec(path, "INSERT OR REPLACE INTO scores(code,trade_date,fundamental,policy,sentiment,"
                "technical,risk,composite,signal,holding_advice,detail_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
          (code, trade_date, 70, 60, 50, 65, 80, composite, signal, _HOLDING,
           json.dumps(detail, ensure_ascii=False)))


def _seed_quote(path, code, trade_date, close, amount=1e8):
    _exec(path, "INSERT OR REPLACE INTO daily_quotes(code,trade_date,open,high,low,close,"
                "volume,amount) VALUES(?,?,?,?,?,?,?,?)",
          (code, trade_date, close, close, close, close, 1000, amount))


def _seed_financials(path, code, **kw):
    cols = ["code", "report_date", *_DETAIL_KEYS[:-1], "debt_ratio", "roe"]
    vals = [code, kw.pop("report_date", "2026-06-30"),
            *(kw[k] for k in _DETAIL_KEYS[:-1]), kw["debt_ratio"], kw["roe"]]
    _exec(path, f"INSERT OR REPLACE INTO financials({','.join(cols)}) "
                f"VALUES({','.join('?' * len(cols))})", vals)


def _row_for(html: str, code: str) -> str:
    """从渲染结果里取出含该股票链接的那一行(<tr>)。"""
    for row in html.split("<tr"):
        if f'href="/stock/{code}"' in row:
            return row
    return ""


# ——— L1/M3:可比公司表里"当前股票"行的财务列 ———

class TestCompsCurrentStockRow:
    def test_self_row_shows_financials(self, web_db):
        """peer_codes 已排除自己,财务查询不把自己并进去时整行恒为 "—"。"""
        _seed_stock(web_db, SELF, "寒武纪", "算力芯片")
        _seed_stock(web_db, PEER, "海光信息", "算力芯片")
        _seed_score(web_db, SELF, "2026-09-17", _detail(1100.0), composite=68.0)
        _seed_score(web_db, PEER, "2026-09-17", {}, composite=61.0)
        _seed_financials(web_db, SELF, revenue_yoy=12.34, profit_yoy=5.67,
                         gross_margin=40.5, rd_intensity=8.75, ocf_to_profit=0.9,
                         debt_ratio=25.5, roe=17.31)
        _seed_quote(web_db, SELF, "2026-09-17", 1100.0)

        html = TestClient(app).get(f"/stock/{SELF}").text
        row = _row_for(html, SELF)
        assert row, "可比公司表应包含当前股票那一行"
        assert "+12.3%" in row          # 营收增速
        assert "40.5%" in row           # 毛利率
        assert "17.3%" in row           # ROE


# ——— L5:买入表单参考价取最新收盘 ———

class TestReferencePrice:
    def test_uses_latest_close_not_score_close(self, web_db):
        _seed_stock(web_db, SELF, "寒武纪", "算力芯片")
        _seed_score(web_db, SELF, "2026-09-16", _detail(88.0))
        _seed_quote(web_db, SELF, "2026-09-16", 88.0)
        _seed_quote(web_db, SELF, "2026-09-17", 99.5)

        html = TestClient(app).get(f"/stock/{SELF}").text
        assert re.search(r'id="trade-price"[^>]*value="99\.50"', html), \
            "参考价必须是最新收盘(99.50),不是评分时点收盘(88.00)"
        assert "最新收盘" in html
        # 评分时点收盘仍展示出来做对比,并标注已过期
        assert "评分时点(2026-09-16)收盘为 88.00" in html


# ——— L2:评分卡显示今日涨跌幅 ———

class TestChangePct:
    def test_index_and_screener_render_change_pct(self, web_db):
        _seed_stock(web_db, SELF, "寒武纪", "算力芯片")
        _seed_score(web_db, SELF, "2026-09-17", _detail(110.0))
        _seed_quote(web_db, SELF, "2026-09-16", 100.0)
        _seed_quote(web_db, SELF, "2026-09-17", 110.0)

        for url in ("/", "/screener"):
            html = TestClient(app).get(url).text
            assert "¥110.00" in html, f"{url} 评分卡应显示价格"
            assert "+10.00%" in html, f"{url} 评分卡应显示今日涨跌幅"


# ——— L7/L8:空态 ———

def _empty_note(risk: dict) -> dict:
    return {
        "generated_at": "2026-09-18 08:30",
        "market": {"index_name": "沪深300", "index_close": None, "index_note": "数据暂缺",
                   "date": "2026-09-18", "index_direction": "up", "index_change_pct": 0.0},
        "top_signals": [], "signal_changes": [],
        "catalysts": {"upcoming": [], "recent": []},
        "risk": risk,
        "disclaimer": "测试",
    }


class TestEmptyStates:
    def test_sector_page_shows_hint_when_no_themes(self, monkeypatch):
        monkeypatch.setattr("mini_aladdin.research.sector_overview.build_sector_overview",
                            lambda cfg=None: {"generated_at": "2026-09-18 08:30", "themes": {}})
        r = TestClient(app).get("/sector")
        assert r.status_code == 200
        assert "暂无行业数据" in r.text

    def test_morning_note_top_table_shows_hint_when_empty(self, monkeypatch):
        monkeypatch.setattr("mini_aladdin.research.morning_note.build_morning_note",
                            lambda cfg=None: _empty_note(
                                {"var_95": None, "concentration_alerts": [],
                                 "stop_loss_alerts": [], "stress_worst": None}))
        r = TestClient(app).get("/morning-note")
        assert r.status_code == 200
        assert "暂无信号" in r.text


# ——— L9:GET 页面不写库 ———

def _count(path, table: str) -> int:
    with db_mod.get_db(path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


class TestSnapshotPersistFlag:
    def test_persist_flag_controls_write(self, tmp_path, monkeypatch):
        """persist=False 只算不落库(不建表、不 INSERT);persist=True 仍照常留痕。"""
        from mini_aladdin.risk import portfolio as rp

        dbfile = tmp_path / "risk.db"
        db_mod.init_db(dbfile)
        monkeypatch.setattr(rp, "get_db", lambda path=None: db_mod.get_db(dbfile))

        def _boom():
            raise AssertionError("persist=False 不应调用 init_db()")

        monkeypatch.setattr(rp, "init_db", _boom)
        snap = rp.build_snapshot(load_config(), persist=False)
        assert snap["snap_date"]
        assert _count(dbfile, "risk_snapshots") == 0

        monkeypatch.setattr(rp, "init_db", lambda: db_mod.init_db(dbfile))
        rp.build_snapshot(load_config(), persist=True)   # 流水线口径
        assert _count(dbfile, "risk_snapshots") == 1

    def test_risk_page_asks_for_no_persist(self, monkeypatch):
        from mini_aladdin.risk import portfolio as rp

        seen = {}

        def spy(cfg=None, persist=True):
            seen["persist"] = persist
            return None   # 页面把 None 当"快照暂不可用"渲染,仍是 200

        monkeypatch.setattr(rp, "build_snapshot", spy)
        r = TestClient(app).get("/risk")
        assert r.status_code == 200
        assert seen["persist"] is False

    def test_morning_note_route_suppresses_persist(self, monkeypatch):
        """晨报的 /morning-note 也走只读口径:快照在 research 层内部调用,拿不到参数。"""
        from mini_aladdin.research import morning_note as mn
        from mini_aladdin.risk import portfolio as rp

        seen = {}

        def spy(cfg=None, persist=True):
            seen["effective"] = persist and not rp._suppress_persist.get()
            return None

        monkeypatch.setattr(rp, "build_snapshot", spy)
        # 只替身掉晨报的数据组装,风险摘要用真实的(它就是内部调 build_snapshot 的那处)
        monkeypatch.setattr(mn, "build_morning_note",
                            lambda cfg=None: _empty_note(mn._risk_summary(cfg or load_config())))
        r = TestClient(app).get("/morning-note")
        assert r.status_code == 200
        assert seen["effective"] is False

    def test_no_persist_scope_is_scoped(self, monkeypatch):
        """no_persist() 只作用于 with 块:流水线口径(默认)仍要落库。"""
        from mini_aladdin.risk import portfolio as rp

        seen = []

        def spy(cfg=None, persist=True):
            seen.append(persist and not rp._suppress_persist.get())
            return None

        monkeypatch.setattr(rp, "build_snapshot", spy)
        from mini_aladdin.research.morning_note import _risk_summary
        with rp.no_persist():
            _risk_summary(load_config())
        _risk_summary(load_config())
        assert seen == [False, True]


class TestSnapshotNoteWording:
    def test_note_says_virtual_portfolio(self, tmp_path, monkeypatch):
        """positions 表是虚拟组合的持仓,口径文案不能写"实际持仓"(L1)。"""
        from mini_aladdin.risk import portfolio as rp

        dbfile = tmp_path / "risk2.db"
        db_mod.init_db(dbfile)
        monkeypatch.setattr(rp, "get_db", lambda path=None: db_mod.get_db(dbfile))
        monkeypatch.setattr(rp, "init_db", lambda: db_mod.init_db(dbfile))
        _exec(dbfile, "INSERT INTO positions(code,shares,avg_cost,opened_at) VALUES(?,?,?,?)",
              (SELF, 100, 1000.0, "2026-09-01"))
        _seed_quote(dbfile, SELF, "2026-09-17", 1100.0)

        snap = rp.build_snapshot(load_config(), persist=False)
        assert snap["simulated"] is False
        assert snap["note"] == "虚拟组合持仓 1 只"


# ——— L10:/api/scores 默认不带 detail_json 原始串 ———

class TestApiScoresPayload:
    def test_raw_flag(self):
        c = TestClient(app)
        plain = c.get("/api/scores").json()
        raw = c.get("/api/scores?raw=1").json()
        if not plain:      # 库里没有评分时载荷为空,无从断言
            pytest.skip("真实库暂无评分数据")
        assert all("detail_json" not in s for s in plain)
        assert all("detail" in s for s in plain)          # 解析后的明细仍在
        assert all("detail_json" in s for s in raw)       # ?raw=1 才带原始串


# ——— L11:thesis 接口的 HTTP 语义 ———

class TestThesisApiSemantics:
    def test_missing_thesis_is_404(self):
        r = TestClient(app).get("/api/thesis/999999")
        assert r.status_code == 404

    def test_invalid_params_is_400(self):
        r = TestClient(app).post("/api/thesis/create", json={})
        assert r.status_code == 400
        assert "参数无效" in str(r.json().get("detail", ""))


# ——— L6:持仓页权益曲线 ———

class TestPortfolioEquityCurve:
    def test_curve_uses_total_equity_and_full_trades(self, monkeypatch):
        from mini_aladdin.execution import virtual_portfolio as vp

        seen = {}

        def fake_positions():
            return {
                "positions": [],
                "account": {"initial_capital": 1000000.0, "cash": 400000.0},
                "summary": {"initial_capital": 1000000.0, "cash": 400000.0,
                            "total_cost": 0.0, "total_market_value": 834567.0,
                            "total_assets": 1234567.0, "total_pnl": 0.0,
                            "total_pnl_pct": 0.0, "position_count": 0},
            }

        def fake_trades(code=None, limit=50):
            seen["limit"] = limit
            return [
                {"code": SELF, "name": "寒武纪", "direction": "buy", "price": 100.0,
                 "shares": 100, "amount": 10000.0, "commission": 5.0,
                 "trade_date": "2026-09-16", "note": ""},
                {"code": SELF, "name": "寒武纪", "direction": "sell", "price": 110.0,
                 "shares": 100, "amount": 11000.0, "commission": 5.0,
                 "trade_date": "2026-09-17", "note": ""},
            ]

        monkeypatch.setattr(vp, "get_positions", fake_positions)
        monkeypatch.setattr(vp, "trade_history", fake_trades)

        r = TestClient(app).get("/portfolio")
        assert r.status_code == 200
        assert seen["limit"] == 500, "曲线要全量交易回推,不能只取 50 笔"
        assert "1234567.0" in r.text, "曲线末点应是总权益(现金 + 持仓市值)"
        assert "0.0005" in r.text, "卖出到账金额要扣 0.05% 印花税"


# ——— 轮询认 stale ———

class TestRefreshPollStale:
    def test_poll_unlocks_button_on_stale(self):
        """僵死(>45 分钟)时按钮必须恢复可用并继续 10s 轮询,否则用户永远点不动。"""
        html = TestClient(app).get("/").text
        assert "st.stale === true" in html
        assert "上次运行疑似僵死(超过45分钟),可重新触发" in html
        assert "setTimeout(poll, 10000)" in html
