import os,json,time,threading,requests,pyotp
from datetime import datetime
from SmartApi import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2

keys=json.load(open("my_keys.json"))
API_KEY=keys.get("api_key") or keys.get("angel_api_key")
CLIENT_ID=keys.get("client_id") or keys.get("user_id")
PIN=keys.get("pin") or keys.get("password")
TOTP_SECRET=keys.get("totp_secret") or keys.get("totp")
BOT_TOKEN=keys.get("bot_token")
CHAT_ID=keys.get("chat_id")

history,latest_ltp,last_alert_time,last_tick_sec,token_to_name,current_atm,instruments_cache={},{},{},{},{},0,[]


def send_telegram(msg):
    try:
        requests.post("https://api."+ "telegram.org/bot"+str(BOT_TOKEN)+"/sendMessage",data={"chat_id":CHAT_ID,"text":msg,"parse_mode":"Markdown"},timeout=5)
        print("Telegram Sent!")
    except Exception as e: print("TG Err:",e)

def load_master_instruments():
    global instruments_cache
    print("Downloading Master File...")
    u="https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    all_inst=requests.get(u,timeout=25).json()
    instruments_cache=[i for i in all_inst if i.get("exch_seg")=="BFO" and i.get("name")=="SENSEX" and i.get("instrumenttype")=="OPTIDX"]
    print("Sensex Contracts:",len(instruments_cache))

def get_strikes_for_atm(atm):
    today=datetime.now().date()
    exps=sorted(list(set(datetime.strptime(i["expiry"],"%d%b%Y").date() for i in instruments_cache if datetime.strptime(i["expiry"],"%d%b%Y").date()>=today)))
    near=exps[0].strftime("%d%b%Y").upper()
    targets=[atm-400,atm-300,atm-200,atm-100,atm,atm+100,atm+200,atm+300,atm+400]

    sel={}
    for i in instruments_cache:
        if i.get("expiry")==near:
            sv=float(i.get("strike",0))/100.0
            if sv in targets:
                sel[f"{int(sv)}_{'CE' if i['symbol'].endswith('CE') else 'PE'}"]=i["token"]
    return sel
active_trades = {}
pending_signals = {}
stats = {"wins": 0, "losses": 0}
spot_state = {"prices": [], "ema9": None, "ltp": 0.0, "move_3m": 0.0}

EMA_BUFFER_PTS = 20.0
EMA_SL_INSIDE_PTS = 18.0

def get_doi_limits(ltp):
    weekday = datetime.now().weekday()
    day_base = {4: 6000, 0: 8000, 1: 10000, 2: 12000, 3: 15000}.get(weekday, 10000)

    if ltp >= 500:
        max_spread, min_doi = 4.0, day_base
    elif ltp >= 250:
        max_spread, min_doi = 2.5, int(day_base * 0.85)
    elif ltp >= 120:
        max_spread, min_doi = 1.5, int(day_base * 0.70)
    else:
        max_spread, min_doi = 1.0, int(day_base * 0.55)

    unwind_doi = int(min_doi * 0.70)
    return max_spread, min_doi, unwind_doi

def get_dynamic_sl_tgt(ltp, direction="CE", spot_price=None, ema9=None):
    if spot_price is not None and ema9 is not None:
        if direction == "CE":
            spot_sl = round(ema9 - EMA_SL_INSIDE_PTS, 2)
            spot_risk = max(spot_price - spot_sl, 15.0)
        else:
            spot_sl = round(ema9 + EMA_SL_INSIDE_PTS, 2)
            spot_risk = max(spot_sl - spot_price, 15.0)
        sl_pts = round(min(max(spot_risk * 0.55, 15.0), 30.0), 2)
    else:
        spot_sl = None
        sl_pts = max(18.0, round(ltp * 0.08, 1))

    t1_pts = round(sl_pts * 2, 2)
    t2_pts = round(sl_pts * 3, 2)
    t3_pts = round(sl_pts * 4, 2)
    return spot_sl, sl_pts, t1_pts, t2_pts, t3_pts

def trigger_confirmed_entry(atm_strike, atm_token, entry_ltp, market_trend, score, sp_ltp, sp_move, sp_ema9, atm_vr, opp_do, trig_name, trig_token, do, vol_ratio, now, entry_mode):
    direction = "CE" if market_trend == "BULLISH" else "PE"
    spot_sl, sl_pts, t1_pts, t2_pts, t3_pts = get_dynamic_sl_tgt(entry_ltp, direction, sp_ltp, sp_ema9)

    sl_price = round(entry_ltp - sl_pts, 2)
    t1_price = round(entry_ltp + t1_pts, 2)
    t2_price = round(entry_ltp + t2_pts, 2)
    t3_price = round(entry_ltp + t3_pts, 2)
    action_label = "MARKET UP ➔ BUY ATM CE" if market_trend == "BULLISH" else "MARKET DOWN ➔ BUY ATM PE"

    msg = (
        f"✅ *ENTRY CONFIRMED ({entry_mode})*\n"
        f"Score: *{score}/100* | Strike: `{atm_strike}`\n"
        f"Action: *{action_label}*\n"
        f"Live Entry Price: *₹{entry_ltp}*\n"
        f"🎯 T1 (1:2): *₹{t1_price}* (+{t1_pts} pts)\n"
        f"🎯 T2 (1:3): *₹{t2_price}* (+{t2_pts} pts)\n"
        f"🎯 T3 (1:4): *₹{t3_price}* (+{t3_pts} pts)\n"
        f"🛑 SL: *₹{sl_price}* (-{sl_pts} pts | Spot SL: {spot_sl})\n"
        f"Spot: *{sp_ltp}* (3m: {sp_move:+.1f} | EMA9: {round(sp_ema9, 1)})\n"
        f"ATM Vol: *{atm_vr}x* | Opp dOI: *{opp_do:+}*\n"
        f"Trigger on: `{trig_name}` | dOI: {do:+} | Vol: {vol_ratio}x"
    )
    print(msg)
    send_telegram(msg)
    active_trades[atm_token] = {
        "direction": direction,
        "entry": entry_ltp,
        "spot_sl": spot_sl,
        "sl_pts": sl_pts,
        "t1_pts": t1_pts,
        "t2_pts": t2_pts,
        "tgt_pts": t3_pts,
        "time": now,
        "max_pts": 0.0,
        "t1_hit": False,
        "t2_hit": False,
        "be_active": False,
        "lock_20": False,
        "trig_token": trig_token,
        "init_do": do,
        "ask_streak": 0
    }
    last_alert_time[trig_token] = now
    last_alert_time[atm_token] = now

def check_pending_signals(token, ltp, now):
    if token not in pending_signals or len(active_trades) > 0:
        return

    ps = pending_signals[token]
    sp_ltp = spot_state.get("ltp", 0)
    sp_ema9 = spot_state.get("ema9")
    if sp_ltp <= 0 or sp_ema9 is None:
        return

    direction = ps["direction"]

    # 5 मिनट (300 सेकंड) में बफ़र सेटअप पूरा न हो तो एक्सपायर करें
    if now - ps["created_at"] > 300:
        del pending_signals[token]
        return

    # उल्टी दिशा के 20 बॉर्डर को तोड़ने पर सेटअप कैंसल करें
    if (direction == "CE" and sp_ltp < sp_ema9 - EMA_BUFFER_PTS) or \
       (direction == "PE" and sp_ltp > sp_ema9 + EMA_BUFFER_PTS):
        del pending_signals[token]
        return

    # चरण 1: स्पॉट 9 EMA के ±20 बफ़र ज़ोन के अंदर आया
    if abs(sp_ltp - sp_ema9) <= EMA_BUFFER_PTS:
        ps["in_buffer"] = True
        if ltp < ps["min_ltp"]:
            ps["min_ltp"] = ltp

    # चरण 2: बफ़र के अंदर आकर वापस ट्रेंड वाले 20 बॉर्डर से बाहर निकले + ₹4 बाउंस हो
    if ps["in_buffer"]:
        ce_out = (direction == "CE" and sp_ltp > sp_ema9 + EMA_BUFFER_PTS)
        pe_out = (direction == "PE" and sp_ltp < sp_ema9 - EMA_BUFFER_PTS)
        if (ce_out or pe_out) and ltp >= ps["min_ltp"] + 4.0:
            del pending_signals[token]
            trigger_confirmed_entry(
                ps["atm_strike"], token, ltp, ps["market_trend"], ps["score"],
                sp_ltp, spot_state.get("move_3m", 0), sp_ema9,
                ps["atm_vr"], ps["opp_do"], ps["trig_name"], ps["trig_token"],
                ps["do"], ps["vol_ratio"], now, "BUFFER ZONE BREAKOUT"
            )



def check_trade_status(name, token, ltp, now, bqty=0, sqty=0):
    if token not in active_trades:
        return
    tr = active_trades[token]
    elapsed = int(now - tr["time"])
    if elapsed < 3:
        return

    mins, secs = divmod(elapsed, 60)
    t_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

    pts = round(ltp - tr["entry"], 2)
    if pts > tr["max_pts"]:
        tr["max_pts"] = pts

    if not tr.get("t1_hit") and pts >= tr["t1_pts"]:
        tr["t1_hit"] = True
        tr["be_active"] = True
        tr["sl_pts"] = 0.0
        send_telegram(f"🎯 *TARGET 1 HIT (1:2 | +{pts} pts)*\nStrike: `{name}` | SL moved to Cost-to-Cost (₹{tr['entry']})")

    if not tr.get("t2_hit") and pts >= tr["t2_pts"]:
        tr["t2_hit"] = True
        tr["lock_20"] = True
        tr["sl_pts"] = -tr["t1_pts"]
        send_telegram(f"🔥 *TARGET 2 HIT (1:3 | +{pts} pts)*\nStrike: `{name}` | SL locked at T1 (+{tr['t1_pts']} pts)")
    

    total = stats["wins"] + stats["losses"]
    # 0. OI WRITER + BID/ASK ORDERBOOK REVERSAL EXIT
    if tr["max_pts"] >= 25.0 and pts >= 8.0:
        _, req_add_doi, req_exit_doi = get_doi_limits(ltp)
        core_strikes = {current_atm - 100, current_atm, current_atm + 100}
        max_ce_write, min_pe_doi = 0, 0
        max_pe_write, min_ce_doi = 0, 0

        for tk, nm in token_to_name.items():
            if tk in history and len(history[tk]["ticks"]) >= 2:
                st_val = int(nm.split("_")[0])
                if st_val in core_strikes:
                    d_oi = history[tk]["ticks"][-1][2] - history[tk]["ticks"][0][2]
                    d_ltp = history[tk]["ticks"][-1][3] - history[tk]["ticks"][0][3]
                    if "_CE" in nm:
                        if d_oi > max_ce_write and d_ltp < 0:
                            max_ce_write = d_oi
                        if d_oi < min_ce_doi:
                            min_ce_doi = d_oi
                    elif "_PE" in nm:
                        if d_oi > max_pe_write and d_ltp < 0:
                            max_pe_write = d_oi
                        if d_oi < min_pe_doi:
                            min_pe_doi = d_oi

        # Order Book में विक्रेताओं का दबाव दोगुना होना (Buyers की जगह Sellers हावी)
        sell_pressure = (sqty >= 2.0 * max(1, bqty))

        is_ce = ("_CE" in name)
        ce_rev = is_ce and (max_ce_write >= req_add_doi) and (min_pe_doi <= -req_exit_doi) and sell_pressure
        pe_rev = (not is_ce) and (max_pe_write >= req_add_doi) and (min_ce_doi <= -req_exit_doi) and sell_pressure

        if ce_rev or pe_rev:
            tgt_gap = round(tr["tgt_pts"] - pts, 2)
            peak_gap = round(tr["tgt_pts"] - tr["max_pts"], 2)
            ob_ratio = round(sqty / max(1, bqty), 1)
            reason_txt = (
                f"CE Write: +{max_ce_write} | PE Exit: {min_pe_doi} | Sell/Buy: {ob_ratio}x"
                if ce_rev else
                f"PE Write: +{max_pe_write} | CE Exit: {min_ce_doi} | Sell/Buy: {ob_ratio}x"
            )
            stats["wins"] += 1
            wr = round((stats["wins"] / (total + 1)) * 100, 1)
            msg = (
                f"🔄 *OI + ORDERBOOK REVERSAL EXIT (+{pts} pts)*\n"
                f"Strike: `{name}`\n"
                f"Entry: ₹{tr['entry']} → Exit: ₹{ltp}\n"
                f"💰 Profit: *+{pts} pts* (Max Peak: +{tr['max_pts']} pts)\n"
                f"🎯 Target Diff: *{tgt_gap} pts bacha* (Peak se: {peak_gap} pts)\n"
                f"⏱️ Time: *{t_str}*\n"
                f"⚠️ Reason: *{reason_txt}*\n"
                f"Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
            )
            print(msg)
            send_telegram(msg)
            del active_trades[token]
            return

    # 1. TARGET HIT
    if pts >= tr["tgt_pts"]:
        stats["wins"] += 1
        wr = round((stats["wins"] / (total + 1)) * 100, 1)
        msg = (
            f"🎯 *TARGET HIT! (+{pts} pts)*\n"
            f"ATM Strike: `{name}`\n"
            f"Entry: ₹{tr['entry']} → Exit: ₹{ltp}\n"
            f"Time: *{t_str}* | Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
        )
        print(msg)
        send_telegram(msg)
        del active_trades[token]

    # 2. PROFIT LOCK / COST-TO-COST / FULL SL (9 EMA ± 18 Spot SL भी शामिल)
    cur_sp = spot_state.get("ltp", 0)
    sp_sl_hit = False
    if tr.get("spot_sl") and cur_sp > 0 and not tr.get("be_active"):
        if tr.get("direction") == "CE" and cur_sp <= tr["spot_sl"]:
            sp_sl_hit = True
        elif tr.get("direction") == "PE" and cur_sp >= tr["spot_sl"]:
            sp_sl_hit = True

    elif pts <= -tr["sl_pts"] or sp_sl_hit:

        if tr.get("lock_20"):
            stats["wins"] += 1
            wr = round((stats["wins"] / (total + 1)) * 100, 1)
            msg = (
                f"🔒 *TRAILING PROFIT LOCK (+{pts} pts)*\n"
                f"ATM Strike: `{name}` | Time: *{t_str}*\n"
                f"Entry: ₹{tr['entry']} → Exit: ₹{ltp}\n"
                f"Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
            )
            print(msg)
            send_telegram(msg)
            del active_trades[token]
        elif tr.get("be_active"):
            msg = (
                f"🛡️ *COST-TO-COST EXIT (0 pts)*\n"
                f"ATM Strike: `{name}` | Time: *{t_str}*\n"
                f"Score: *{stats['wins']}W / {stats['losses']}L*"
            )
            print(msg)
            send_telegram(msg)
            del active_trades[token]
        else:
            stats["losses"] += 1
            wr = round((stats["wins"] / (total + 1)) * 100, 1)
            msg = (
                f"🛑 *SL HIT ({pts} pts)*\n"
                f"ATM Strike: `{name}`\n"
                f"Entry: ₹{tr['entry']} → Exit: ₹{ltp}\n"
                f"Time: *{t_str}* (Max Peak: +{tr['max_pts']} pts)\n"
                f"Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
            )
            print(msg)
            send_telegram(msg)
            del active_trades[token]




def analyze_strike(name, token, data):
    check_pending_signals(token, ltp, now)
    
    now = time.time()
    ltp = data.get("last_traded_price", 0) / 100.0
    if ltp <= 0:
        return

    latest_ltp[token] = ltp

    vol = data.get("volume_trade_for_the_day", 0)
    oi = data.get("open_interest", 0)
    bqty = data.get("total_buy_quantity", 1)
    sqty = data.get("total_sell_quantity", 1)
    check_trade_status(name, token, ltp, now, bqty, sqty)

    # Angel One और CPU सुरक्षा: प्रति सेकंड सिर्फ 1 बार भारी गणना होगी
    if now - last_tick_sec.get(token, 0) < 1.0:
        return
    last_tick_sec[token] = now

    bid = data["best_5_buy_data"][0]["price"] / 100.0 if data.get("best_5_buy_data") else ltp
    ask = data["best_5_sell_data"][0]["price"] / 100.0 if data.get("best_5_sell_data") else ltp

    # सुबह 9:00 AM से डेटा रिकॉर्ड करना शुरू
    ist_now = datetime.utcfromtimestamp(now + 19800)
    cur_hm = ist_now.hour * 100 + ist_now.minute
    if cur_hm < 900 or cur_hm > 1515:
        return

    if token not in history:
        history[token] = {"ticks": [(now, vol, oi, ltp)], "vl": [], "last_v_time": now, "last_v": vol}
        return

    h = history[token]
    h["ticks"].append((now, vol, oi, ltp))

    # 3-मिनट (180 सेकंड) की रोलिंग विंडो: 3 मिनट से पुराना डेटा खिसकता जाएगा
    while len(h["ticks"]) > 1 and (now - h["ticks"][0][0]) > 180:
        h["ticks"].pop(0)

    # हर 3 मिनट पर औसत वॉल्यूम (av) अपडेट
    if now - h["last_v_time"] >= 180:
        slot_dv = max(0, vol - h["last_v"])
        h["vl"].append(slot_dv)
        if len(h["vl"]) > 10:
            h["vl"].pop(0)
        h["last_v_time"] = now
        h["last_v"] = vol

    # कम से कम 3 मिनट (180 सेकंड) का डेटा जमा होने दें ताकि 10-मिनट की तुलना सही हो
    base_t, base_v, base_o, base_l = h["ticks"][0]
    if (now - base_t) < 60:
        return

    # 9:15 AM से 2:55 PM तक ही नए सिग्नल
    if cur_hm < 915 or cur_hm > 1455:
        return

    # Single Active Trade Lock: एक ट्रेड पूरा होने से पहले दूसरा सिग्नल नहीं
    if len(active_trades) > 0 or len(pending_signals) > 0:
        return


    # लाइन 183 से 246 की जगह इसे पेस्ट करें (def analyze_strike के अंदर):
    max_spread, min_doi, unwind_doi = get_doi_limits(ltp)

    spread = round(ask - bid, 2)
    if spread > max_spread or spread < 0:
        return

    dv = max(0, vol - base_v)
    do = oi - base_o
    dl = round(ltp - base_l, 2)
    pct_dl = (dl / base_l) * 100 if base_l > 0 else 0
    av = (sum(h["vl"]) / len(h["vl"])) if h["vl"] else max(1, dv)

    ice = dv / max(1, sqty)
    if sqty >= 6 * bqty and ice < 0.10:
        return

    ss, cs = 0, 0
    signal_tag = ""

    # 1. Fresh Writing (नए राइटर आए: OI बढ़ा + प्रीमियम गिरा)
    if do >= min_doi and dl < 0:
        ss += 35
        signal_tag = "FRESH WRITING"
    # 2. Short Covering (राइटर भागे: OI घटा + प्रीमियम तेज़ी से बढ़ा)
    elif do <= -unwind_doi and pct_dl >= 6.0:
        cs += 40
        signal_tag = "SHORT COVERING"
    # 3. Long Unwinding (खरीदार बाहर निकले: OI घटा + प्रीमियम तेज़ी से गिरा)
    elif do <= -unwind_doi and pct_dl <= -6.0:
        ss += 35
        signal_tag = "LONG UNWINDING"

    # 4. Volume Spike (वॉल्यूम दोगुना या 1.3x)
    if dv >= 2.0 * av:
        ss += 25
        cs += 25
    elif dv >= 1.3 * av:
        ss += 15
        cs += 15

    # 5. Iceberg और Order Book दबाव (Buy vs Sell Quantity)
    if ice >= 2.0 and dl < 0:
        ss += 25
    elif sqty >= 2.0 * bqty:
        ss += 20

    if bqty >= 2.0 * sqty:
        cs += 25

    # 6. Price Action और Breakout Momentum (बिना बड़े dOI के तेज़ ब्रेकआउट पकड़ने के लिए)
    if dl < 0:
        ss += 15
    if dl > 0:
        cs += 15

    # अगर 3 मिनट में प्रीमियम 12% से ज़्यादा फटा है और वॉल्यूम 2.2x है (Breakout Spike)
    if pct_dl >= 12.0 and dv >= 2.2 * av:
        cs += 25
        signal_tag = "BREAKOUT SPIKE"

    vol_ratio = round(dv / max(1, av), 1)
    if vol_ratio < 1.2 or (now - last_alert_time.get(token, 0)) < 180:
        return

    is_c = "CE" in name
    market_trend = None
    score = 0

    if ss >= 75:
        market_trend = "BEARISH" if is_c else "BULLISH"
        score = ss
    elif cs >= 75 and vol_ratio >= 1.3:
        market_trend = "BULLISH" if is_c else "BEARISH"
        score = cs


    if market_trend:
        # 1. Spot 9 EMA और 3-मिनट मोमेंटम चेक
        sp_ltp, sp_ema9, sp_move = spot_state["ltp"], spot_state["ema9"], spot_state["move_3m"]
        if sp_ltp <= 0 or sp_ema9 is None:
            return
        if market_trend == "BULLISH" and not (sp_ltp > sp_ema9 and sp_move >= 35.0):
            return
        if market_trend == "BEARISH" and not (sp_ltp < sp_ema9 and sp_move <= -35.0):
            return

        # 2. ATM और Opposite ATM हेजिंग ट्रैप चेक
        atm_strike = f"{current_atm}_CE" if market_trend == "BULLISH" else f"{current_atm}_PE"
        opp_strike = f"{current_atm}_PE" if market_trend == "BULLISH" else f"{current_atm}_CE"

        atm_token = next((t for t, n in token_to_name.items() if n == atm_strike), None)
        opp_token = next((t for t, n in token_to_name.items() if n == opp_strike), None)

        if not (atm_token and opp_token and atm_token in latest_ltp and opp_token in latest_ltp):
            return
        if atm_token not in history or opp_token not in history:
            return

        entry_ltp = latest_ltp[atm_token]
        opp_ltp = latest_ltp[opp_token]

        # ATM के पिछले 3 मिनट के आँकड़े
        _, a_bv, a_bo, a_bl = history[atm_token]["ticks"][0]
        _, a_lv, a_lo, _ = history[atm_token]["ticks"][-1]
        atm_dv = max(0, a_lv - a_bv)
        atm_dl = round(entry_ltp - a_bl, 2)
        atm_av = (sum(history[atm_token]["vl"]) / len(history[atm_token]["vl"])) if history[atm_token]["vl"] else max(1, atm_dv)
        atm_vr = round(atm_dv / max(1, atm_av), 1)

        # Opposite ATM के पिछले 3 मिनट के आँकड़े
        _, _, o_bo, o_bl = history[opp_token]["ticks"][0]
        _, _, o_lo, _ = history[opp_token]["ticks"][-1]
        opp_do = o_lo - o_bo
        opp_dl = round(opp_ltp - o_bl, 2)

        # पुष्टि: खरीदे जाने वाले ATM का दाम और वॉल्यूम (1.4x) बढ़े + सामने वाले ATM का दाम गिरे और OI बढ़े
        if not (entry_ltp > 0 and atm_dl > 0 and atm_vr >= 1.4 and opp_dl < 0 and opp_do > 0):
            return

        if len(active_trades) == 0 and len(pending_signals) == 0:
            action_label = "MARKET UP ➔ BUY ATM CE" if market_trend == "BULLISH" else "MARKET DOWN ➔ BUY ATM PE"
            distance_from_ema = abs(sp_ltp - sp_ema9)

            if distance_from_ema <= EMA_BUFFER_PTS:
                trigger_confirmed_entry(
                    atm_strike, atm_token, entry_ltp, market_trend, score,
                    sp_ltp, sp_move, sp_ema9, atm_vr, opp_do,
                    name, token, do, vol_ratio, now, "DIRECT 9-EMA ZONE"
                )
            else:
                direction = "CE" if market_trend == "BULLISH" else "PE"
                pending_signals[atm_token] = {
                    "atm_strike": atm_strike,
                    "direction": direction,
                    "market_trend": market_trend,
                    "score": score,
                    "created_at": now,
                    "in_buffer": False,
                    "min_ltp": entry_ltp,
                    "atm_vr": atm_vr,
                    "opp_do": opp_do,
                    "trig_name": name,
                    "trig_token": token,
                    "do": do,
                    "vol_ratio": vol_ratio
                }
                wait_msg = (
                    f"📡 *SETUP ALERT — 9 EMA बफ़र ज़ोन का इंतज़ार ({score}/100)*\n"
                    f"ATM Strike: `{atm_strike}` | Action: *{action_label}*\n"
                    f"Current Premium: *₹{entry_ltp}*\n"
                    f"Spot: *{sp_ltp}* (9 EMA: *{round(sp_ema9, 1)}* | दूरी: *{distance_from_ema:.1f} pts*)\n"
                    f"⏳ *स्थिति:* Spot अभी ±20 ज़ोन से बाहर है। ज़ोन ({round(sp_ema9-20,1)} - {round(sp_ema9+20,1)}) के अंदर आकर वापस बाहर निकलते ही *ENTRY CONFIRMED* मैसेज आएगा।"
                )
                print(wait_msg)
                send_telegram(wait_msg)
                last_alert_time[token] = now
                last_alert_time[atm_token] = now
        
def monitor_spot(api, sws):
    global current_atm, token_to_name
    sub_atm = current_atm
    while True:
        time.sleep(5)
        try:
            now = time.time()
            sp = api.ltpData("BSE", "SENSEX", "99919000")["data"]["ltp"]
            spot_state["ltp"] = sp

            # 3-मिनट का Spot मूव अपडेट (पुराना डेटा अपने आप निकलता रहेगा)
            spot_state["prices"].append((now, sp))
            while len(spot_state["prices"]) > 1 and (now - spot_state["prices"][0][0]) > 180:
                spot_state["prices"].pop(0)
            spot_state["move_3m"] = round(sp - spot_state["prices"][0][1], 2)

            # हर 1 मिनट पर 9 EMA अपडेट
            cur_min = int(now // 60)
            if spot_state["ema9"] is None:
                spot_state["ema9"] = sp
                spot_state["last_ema_min"] = cur_min
            elif cur_min > spot_state["last_ema_min"]:
                k = 2 / (9 + 1)
                spot_state["ema9"] = (sp * k) + (spot_state["ema9"] * (1 - k))
                spot_state["last_ema_min"] = cur_min

            na = round(sp / 100) * 100
            current_atm = na
            if abs(na - sub_atm) >= 300:
                old = [t for t in token_to_name.keys() if t not in active_trades]
                if old:
                    sws.unsubscribe("s_corr", 3, [{"exchangeType": 4, "tokens": old}])
                ns = get_strikes_for_atm(na)
                new_t2n = {v: k for k, v in ns.items()}
                for old_t in list(history.keys()):
                    if old_t not in new_t2n and old_t not in active_trades:
                        history.pop(old_t, None)
                        latest_ltp.pop(old_t, None)
                        last_tick_sec.pop(old_t, None)

                for act_t in active_trades:
                    if act_t in token_to_name:
                        new_t2n[act_t] = token_to_name[act_t]

                token_to_name = new_t2n
                sub_atm = na
                sws.subscribe("s_corr", 3, [{"exchangeType": 4, "tokens": list(ns.values())}])
                send_telegram(f"AUTO-REBALANCE Spot:{sp} New:{list(ns.keys())}")
        except Exception as e:
            print("Rebal Err:", e)


BOT_STARTED_ONCE = False

def start_bot():
    global current_atm, token_to_name, BOT_STARTED_ONCE
    print("Logging in...")
    api = SmartConnect(api_key=API_KEY)
    ses = api.generateSession(CLIENT_ID, PIN, pyotp.TOTP(TOTP_SECRET).now())
    if not ses["status"]:
        print("Login Failed:", ses)
        return

    at, ft = ses["data"]["jwtToken"], api.getfeedToken()
    print("Login OK!")
    load_master_instruments()

    sp = api.ltpData("BSE", "SENSEX", "99919000")["data"]["ltp"]
    current_atm = round(sp / 100) * 100
    st = get_strikes_for_atm(current_atm)
    token_to_name = {v: k for k, v in st.items()}

    ws_connected = {"active": False}

    def connect_ws():
        sws = SmartWebSocketV2(at, API_KEY, CLIENT_ID, ft)

        def on_data(w, m):
            t = m.get("token")
            if t in token_to_name:
                analyze_strike(token_to_name[t], t, m)

        def on_open(w):
            global BOT_STARTED_ONCE
            ws_connected["active"] = True
            print("Live WebSocket Connected!")
            sws.subscribe("s_corr", 3, [{"exchangeType": 4, "tokens": list(st.values())}])

            # स्टार्ट मैसेज और स्पॉट मॉनिटर पूरे सेशन में केवल 1 बार चलेंगे
            if not BOT_STARTED_ONCE and not os.path.exists("/tmp/bot_started.lock"):
                BOT_STARTED_ONCE = True
                open("/tmp/bot_started.lock", "w").close()
                send_telegram(f"Sensex Pro Bot Started! Spot:{sp} ATM:{current_atm} Strikes:{list(st.keys())}")
                threading.Thread(target=monitor_spot, args=(api, sws), daemon=True).start()

        def on_close(w, *args):
            ws_connected["active"] = False
            print("WS Closed by server.")

        def on_error(w, err):
            ws_connected["active"] = False
            print("WS Err:", err)

        sws.on_open = on_open
        sws.on_data = on_data
        sws.on_close = on_close
        sws.on_error = on_error
        sws.connect()

    # पहला कनेक्शन बैकग्राउंड थ्रेड में चालू करें ताकि मुख्य लूप स्क्रिप्ट को जिंदा रखे
    threading.Thread(target=connect_ws, daemon=True).start()
    time.sleep(5)

    # स्थायी Keep-Alive गार्ड: 3:25 PM IST तक बॉट को बंद नहीं होने देगा
    while True:
        now_utc = datetime.utcnow()
        # 09:55 UTC = दोपहर 3:25 PM IST (बाज़ार बंद होने का समय)
        if (now_utc.hour == 9 and now_utc.minute >= 55) or now_utc.hour > 9:
            print("🏁 Market Closed (3:25 PM IST). Stopping Bot cleanly.")
            break

        # केवल तभी री-कनेक्ट करें जब कनेक्शन सचमुच टूटा हो (ws_connected["active"] == False)
        if not ws_connected["active"]:
            print("🔄 Reconnecting WebSocket cleanly...")
            threading.Thread(target=connect_ws, daemon=True).start()
            time.sleep(10)

        time.sleep(5)

if __name__ == "__main__":
    start_bot()
