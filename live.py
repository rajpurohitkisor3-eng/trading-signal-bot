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
pending_signal = None
stats = {"wins": 0, "losses": 0}
spot_state = {"prices": [], "ema9": None, "last_ema_min": -1, "ltp": 0.0, "move_3m": 0.0}

# लाइन 46 के ठीक बाद इसे पेस्ट करें:
def get_doi_limits(ltp):
    weekday = datetime.now().weekday() # 0=Mon, 1=Tue, 2=Wed, 3=Thu, 4=Fri
    # दिन के हिसाब से बेस dOI लिमिट (पहले की तुलना में प्रैक्टिकल और सटीक)
    day_base = {4: 6000, 0: 8000, 1: 10000, 2: 14000, 3: 20000}.get(weekday, 10000)
    
    if ltp >= 500:
        max_spread, min_doi = 4.0, day_base
    elif ltp >= 250:
        max_spread, min_doi = 2.5, int(day_base * 1.3)
    elif ltp >= 120:
        max_spread, min_doi = 1.5, int(day_base * 1.6)
    else:
        max_spread, min_doi = 1.0, int(day_base * 2.0)
        
    # Short Covering और Long Unwinding के लिए 70% लिमिट
    unwind_doi = int(min_doi * 0.70)
    return max_spread, min_doi, unwind_doi

def get_dynamic_sl_tgt(ltp):
    sl_pts = max(20.0, round(ltp * 0.08, 1))
    tgt_pts = max(50.0, round(sl_pts * 2.5, 1))
    return sl_pts, tgt_pts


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

    if pts >= 50.0:
        tr["sl_pts"] = -25.0
        tr["lock_20"] = True
        tr["be_active"] = True
    elif pts >= 30.0 and not tr.get("be_active"):
        tr["sl_pts"] = 0.0
        tr["be_active"] = True

    total = stats["wins"] + stats["losses"]
    # SPOT 9 EMA ± 20 SL (Call के लिए EMA9-20, Put के लिए EMA9+20)
    sp_ltp, sp_ema9 = spot_state["ltp"], spot_state["ema9"]
    if tr.get("ema_sl") and sp_ltp > 0 and sp_ema9 is not None:
        is_ce = ("_CE" in name)
        if (is_ce and sp_ltp <= sp_ema9 - 20.0) or ((not is_ce) and sp_ltp >= sp_ema9 + 20.0):
            stats["losses"] += 1
            wr = round((stats["wins"] / (total + 1)) * 100, 1)
            msg = f"🛑 *SPOT EMA20 SL HIT ({pts} pts)*\nStrike: `{name}` | Entry: ₹{tr['entry']} → Exit: ₹{ltp}\nSpot: *{sp_ltp}* (EMA9: {round(sp_ema9,1)})\nTime: *{t_str}* | Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
            print(msg)
            send_telegram(msg)
            del active_trades[token]
            return

    # 0. OI WRITER + BID/ASK ORDERBOOK REVERSAL EXIT
    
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

    # 2. PROFIT LOCK / COST-TO-COST / FULL SL HIT
    elif pts <= -tr["sl_pts"]:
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
    if len(active_trades) > 0:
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


    global pending_signal
    if market_trend:
        sp_ltp, sp_ema9, sp_move = spot_state["ltp"], spot_state["ema9"], spot_state["move_3m"]
        if sp_ltp <= 0 or sp_ema9 is None:
            return
        ema_upper, ema_lower = sp_ema9 + 20.0, sp_ema9 - 20.0
        in_zone = (ema_lower <= sp_ltp <= ema_upper)

        if market_trend == "BULLISH" and not (sp_ltp >= ema_lower and sp_move >= 35.0):
            return
        if market_trend == "BEARISH" and not (sp_ltp <= ema_upper and sp_move <= -35.0):
            return

        atm_strike = f"{current_atm}_CE" if market_trend == "BULLISH" else f"{current_atm}_PE"
        opp_strike = f"{current_atm}_PE" if market_trend == "BULLISH" else f"{current_atm}_CE"
        atm_token = next((t for t, n in token_to_name.items() if n == atm_strike), None)
        opp_token = next((t for t, n in token_to_name.items() if n == opp_strike), None)
        if not (atm_token and opp_token and atm_token in latest_ltp and opp_token in latest_ltp):
            return
        if atm_token not in history or opp_token not in history:
            return

        entry_ltp, opp_ltp = latest_ltp[atm_token], latest_ltp[opp_token]
        _, a_bv, a_bo, a_bl = history[atm_token]["ticks"][0]
        _, a_lv, a_lo, _ = history[atm_token]["ticks"][-1]
        atm_dv = max(0, a_lv - a_bv)
        atm_dl = round(entry_ltp - a_bl, 2)
        atm_av = (sum(history[atm_token]["vl"]) / len(history[atm_token]["vl"])) if history[atm_token]["vl"] else max(1, atm_dv)
        atm_vr = round(atm_dv / max(1, atm_av), 1)
        _, _, o_bo, o_bl = history[opp_token]["ticks"][0]
        _, _, o_lo, _ = history[opp_token]["ticks"][-1]
        opp_do, opp_dl = o_lo - o_bo, round(opp_ltp - o_bl, 2)

        if not (entry_ltp > 0 and atm_dl > 0 and atm_vr >= 1.4 and opp_dl < 0 and opp_do > 0):
            return

        if len(active_trades) == 0:
            # केस A: ज़ोन के अंदर सिग्नल बना -> उसी स्ट्राइक पर सीधी एंट्री + Spot EMA20 SL
            if in_zone:
                sl_pts, tgt_pts = get_dynamic_sl_tgt(entry_ltp)
                spot_sl = round(ema_lower if market_trend == "BULLISH" else ema_upper, 1)
                send_telegram(f"🚨 *DIRECT ZONE ENTRY ({score}/100)*\nStrike: `{atm_strike}` | Live Entry: *₹{entry_ltp}*\n🎯 Target: *₹{round(entry_ltp+tgt_pts,2)}* (+{tgt_pts}) | 🛑 Spot SL: *{spot_sl}* (EMA9{'-20' if market_trend=='BULLISH' else '+20'})\nSpot: *{sp_ltp}* | Trigger: `{name}`")
                active_trades[atm_token] = {"entry": entry_ltp, "sl_pts": sl_pts, "tgt_pts": tgt_pts, "time": now, "max_pts": 0.0, "be_active": False, "lock_20": False, "ema_sl": True, "trig_token": token, "init_do": do, "ask_streak": 0}
                last_alert_time[token], last_alert_time[atm_token], pending_signal = now, now, None
            # केस B: ज़ोन के बाहर सिग्नल बना -> वही स्ट्राइक सेव करें (Pullback + 5pt Breakout का इंतज़ार)
            elif pending_signal is None or pending_signal["trend"] != market_trend:
                pending_signal = {"trend": market_trend, "atm_strike": atm_strike, "atm_token": atm_token, "score": score, "trig_name": name, "trig_token": token, "do": do, "vol_ratio": vol_ratio, "entered_zone": False}
                last_alert_time[token] = now
                send_telegram(f"⏳ *OUTSIDE ZONE SIGNAL (Hold):* `{atm_strike}` ({market_trend})\nSpot: *{sp_ltp}* | EMA9±20 ज़ोन में आकर +5pt बाहर निकलते ही इसी स्ट्राइक की Live Price पर Entry होगी।")
    
    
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
            global pending_signal
            if pending_signal is not None and len(active_trades) == 0:
                ema9, tr_dir = spot_state["ema9"], pending_signal["trend"]
                z_up, z_dn = ema9 + 20.0, ema9 - 20.0
                if not pending_signal["entered_zone"]:
                    if z_dn <= sp <= z_up:
                        pending_signal["entered_zone"] = True
                    elif (tr_dir == "BULLISH" and sp < z_dn) or (tr_dir == "BEARISH" and sp > z_up):
                        pending_signal = None
                else:
                    if (tr_dir == "BULLISH" and sp < z_dn) or (tr_dir == "BEARISH" and sp > z_up):
                        send_telegram(f"❌ *SETUP CANCELLED:* Spot ने विपरीत दिशा में EMA9±20 ज़ोन तोड़ दिया (Spot: {sp})")
                        pending_signal = None
                    elif (tr_dir == "BULLISH" and sp >= z_up + 5.0) or (tr_dir == "BEARISH" and sp <= z_dn - 5.0):
                        atm_tk, atm_st = pending_signal["atm_token"], pending_signal["atm_strike"]
                        entry_ltp = latest_ltp.get(atm_tk, 0)
                        if entry_ltp > 0:
                            sl_pts, tgt_pts = get_dynamic_sl_tgt(entry_ltp)
                            spot_sl = round(z_dn if tr_dir == "BULLISH" else z_up, 1)
                            send_telegram(f"🚨 *CONFIRMED RETEST ENTRY ({pending_signal['score']}/100)*\nStrike: `{atm_st}` | Live Entry: *₹{entry_ltp}*\n🎯 Target: *₹{round(entry_ltp+tgt_pts,2)}* (+{tgt_pts}) | 🛑 Spot SL: *{spot_sl}* (EMA9{'-20' if tr_dir=='BULLISH' else '+20'})\nSpot: *{sp}* (EMA9±20 +5pt BO)")
                            active_trades[atm_tk] = {"entry": entry_ltp, "sl_pts": sl_pts, "tgt_pts": tgt_pts, "time": now, "max_pts": 0.0, "be_active": False, "lock_20": False, "ema_sl": True, "trig_token": pending_signal["trig_token"], "init_do": pending_signal["do"], "ask_streak": 0}
                            last_alert_time[atm_tk], pending_signal = now, None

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


def start_bot():
    global current_atm,token_to_name
    print("Logging in...")
    api=SmartConnect(api_key=API_KEY)
    ses=api.generateSession(CLIENT_ID,PIN,pyotp.TOTP(TOTP_SECRET).now())
    if not ses["status"]: print("Login Failed:",ses);return
    at,ft=ses["data"]["jwtToken"],api.getfeedToken()
    print("Login OK!")
    load_master_instruments()
    sp=api.ltpData("BSE","SENSEX","99919000")["data"]["ltp"]
    current_atm=round(sp/100)*100
    st=get_strikes_for_atm(current_atm)
    token_to_name={v:k for k,v in st.items()}
    sws=SmartWebSocketV2(at,API_KEY,CLIENT_ID,ft)
    def on_data(w,m):
        t=m.get("token")
        if t in token_to_name: analyze_strike(token_to_name[t],t,m)
    def on_open(w):
        print("Live Connected!")
        send_telegram(f"Sensex Pro Bot Started! Spot:{sp} ATM:{current_atm} Strikes:{list(st.keys())}")
        sws.subscribe("s_corr",3,[{"exchangeType":4,"tokens":list(st.values())}])
        threading.Thread(target=monitor_spot,args=(api,sws),daemon=True).start()
    sws.on_open,sws.on_data,sws.on_error=on_open,on_data,lambda w,e:print("WS Err:",e)
    sws.connect()

if __name__=="__main__": start_bot()
