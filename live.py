import os,json,time,threading,requests,pyotp
from datetime import datetime, timedelta
import pandas as pd

from SmartApi import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2

keys=json.load(open("my_keys.json"))
API_KEY=keys.get("api_key") or keys.get("angel_api_key")
CLIENT_ID=keys.get("client_id") or keys.get("user_id")
PIN=keys.get("pin") or keys.get("password")
TOTP_SECRET=keys.get("totp_secret") or keys.get("totp")
BOT_TOKEN=keys.get("bot_token")
CHAT_ID=keys.get("chat_id")

history,last_alert_time,token_to_name,current_atm,instruments_cache={},{},{},0,[]
latest_ltp = {}
live_ticks = {}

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
stats = {"wins": 0, "losses": 0}

def get_dynamic_sl_tgt(ltp):
    sl_pts = max(8.0, round(ltp * 0.05, 1))
    tgt_pts = round(sl_pts * 2.2, 1)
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

    if pts >= 22.0:
        tr["sl_pts"] = -10.0
        tr["be_active"] = True
    elif pts >= 12.0 and not tr.get("be_active"):
        tr["sl_pts"] = 0.0
        tr["be_active"] = True
 

    total = stats["wins"] + stats["losses"]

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

   

    # 3. COST-TO-COST या FULL SL HIT
    elif pts <= -tr["sl_pts"]:
        if tr.get("be_active"):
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
api_client = None
last_trend_check = 0
cached_trend = {"ema9": 0, "st_dir": 0, "close": 0}

def get_sensex_3m_trend():
    global last_trend_check, cached_trend
    if api_client is None:
        return cached_trend
    if time.time() - last_trend_check < 15 and cached_trend["ema9"] > 0:
        return cached_trend

    try:
        to_date = datetime.now().strftime("%Y-%m-%d %H:%M")
        from_date = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d 09:15")
        params = {
            "exchange": "BSE",
            "symboltoken": "99919000",
            "interval": "THREE_MINUTE",
            "fromdate": from_date,
            "todate": to_date
        }
        res = api_client.getCandleData(params)
        if not res or not res.get("data"):
            return cached_trend

        df = pd.DataFrame(res["data"], columns=["time", "open", "high", "low", "close", "volume"])
        df[["open", "high", "low", "close"]] = df[["open", "high", "low", "close"]].astype(float)

        df["ema9"] = df["close"].ewm(span=9, adjust=False).mean()

        period, mult = 10, 3.0
        hl2 = (df["high"] + df["low"]) / 2.0
        tr = pd.concat([
            df["high"] - df["low"],
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"] - df["close"].shift(1)).abs()
        ], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1/period, adjust=False).mean()

        upper = hl2 + mult * atr
        lower = hl2 - mult * atr
        st_dir = [1] * len(df)
        final_upper = upper.copy()
        final_lower = lower.copy()

        for i in range(1, len(df)):
            final_upper.iloc[i] = upper.iloc[i] if (upper.iloc[i] < final_upper.iloc[i-1] or df["close"].iloc[i-1] > final_upper.iloc[i-1]) else final_upper.iloc[i-1]
            final_lower.iloc[i] = lower.iloc[i] if (lower.iloc[i] > final_lower.iloc[i-1] or df["close"].iloc[i-1] < final_lower.iloc[i-1]) else final_lower.iloc[i-1]

            if st_dir[i-1] == 1:
                st_dir[i] = -1 if df["close"].iloc[i] < final_lower.iloc[i] else 1
            else:
                st_dir[i] = 1 if df["close"].iloc[i] > final_upper.iloc[i] else -1

        last_row = df.iloc[-1]
        cached_trend = {
            "close": last_row["close"],
            "ema9": round(last_row["ema9"], 2),
            "st_dir": st_dir[-1]
        }
        last_trend_check = time.time()
    except Exception as e:
        print("Trend Filter Error:", e)

    return cached_trend
 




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
    live_ticks[token] = {"ltp": ltp, "oi": oi, "vol": vol, "bqty": bqty, "sqty": sqty}

    check_trade_status(name, token, ltp, now, bqty, sqty)
    bid = data["best_5_buy_data"][0]["price"] / 100.0 if data.get("best_5_buy_data") else ltp
    ask = data["best_5_sell_data"][0]["price"] / 100.0 if data.get("best_5_sell_data") else ltp
    
    if token not in history:
        history[token] = {"t": now, "v": vol, "o": oi, "l": ltp, "vl": [], "do": 0, "ticks": []}
        return

    h = history[token]
    h["ticks"].append((now, vol, oi, ltp))
    
    while h["ticks"] and (now - h["ticks"][0][0] > 180):
        h["ticks"].pop(0)

    if now - h["ticks"][0][0] < 15:
        return

    base_t, base_v, base_o, base_l = h["ticks"][0]
    dv = max(0, vol - base_v)
    do = oi - base_o
    dl = round(ltp - base_l, 2)

    if now - h["t"] >= 180:
        cycle_dv = max(0, vol - h["v"])
        h["vl"].append(cycle_dv)
        if len(h["vl"]) > 10:
            h["vl"].pop(0)
        h["t"], h["v"], h["o"], h["l"] = now, vol, oi, ltp

    av = (sum(h["vl"]) / len(h["vl"])) if h["vl"] else max(1, dv * 0.6)
    h["do"] = do

    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    cur_hm = ist_now.hour * 100 + ist_now.minute
    if cur_hm < 925 or cur_hm > 1455:
        return

    spread = round(ask - bid, 2)
    if av == 0 or spread > 15:
        return

    ice = dv / max(1, sqty)
    if sqty >= 6 * bqty and ice < 0.25:
        return

    day_doi_limits = {
        0: 15000,
        1: 20000,
        2: 40000,
        3: 65000,
        4: 12000
    }
    min_doi = day_doi_limits.get(ist_now.weekday(), 25000)


        ss, cs, is_ice = 0, 0, False
        if do >= min_doi: ss += 35
        elif do <= -min_doi and dl > 0: cs += 35

        
        if dv >= 2.5 * av: ss += 25; cs += 25
        elif dv >= 1.5 * av: ss += 15; cs += 15
        if ice >= 2.0 and dl <= 0: ss += 25; is_ice = True
        elif sqty >= 2.0 * bqty: ss += 20
        if bqty >= 2.0 * sqty: cs += 25
        if dl <= 0: ss += 15
        if dl > 0: cs += 15
        
        vol_ratio = round(dv / av, 1)
        if vol_ratio < 1.3 or (now - last_alert_time.get(token, 0) < 300):
            return
            
        is_c = "CE" in name
        market_trend = None
        score = 0
        
        if ss >= 75:
            market_trend = "BEARISH" if is_c else "BULLISH"
            score = ss
        elif cs >= 75 and vol_ratio >= 1.5:
            market_trend = "BULLISH" if is_c else "BEARISH"
            score = cs
    missing = []
    if ss >= 75:
        if do < min_doi: missing.append("dOI(-35)")
        if dv < 1.5 * av: missing.append("Vol(-25)")
        elif dv < 2.5 * av: missing.append("Vol2.5x(-10)")
        if not (ice >= 2.0 and dl <= 0):
            if sqty >= 2.0 * bqty: missing.append("NoIce(-5)")
            else: missing.append("Pressure(-25)")
        if dl > 0: missing.append("PriceDrop(-15)")
    else:
        if not (do <= -min_doi and dl > 0): missing.append("dOI_Exit(-35)")
        if dv < 1.5 * av: missing.append("Vol(-25)")
        elif dv < 2.5 * av: missing.append("Vol2.5x(-10)")
        if bqty < 2.0 * sqty: missing.append("BuyQty(-25)")
        if dl <= 0: missing.append("PriceUp(-15)")
    missing_txt = ", ".join(missing) if missing else "None (All Strong ✅)"

        
        trend = get_sensex_3m_trend()
        if trend["ema9"] > 0:
            if market_trend == "BULLISH" and not (trend["close"] > trend["ema9"]):
                return
            if market_trend == "BEARISH" and not (trend["close"] < trend["ema9"]):
                return



            
        if market_trend:
            atm_strike = f"{current_atm}_CE" if market_trend == "BULLISH" else f"{current_atm}_PE"
            atm_token = next((t for t, n in token_to_name.items() if n == atm_strike), None)
            
            if atm_token and atm_token in latest_ltp and len(active_trades) == 0:

                entry_ltp = latest_ltp[atm_token]
                if entry_ltp > 0:
                    sl_pts, tgt_pts = get_dynamic_sl_tgt(entry_ltp)
                    tgt_price = round(entry_ltp + tgt_pts, 2)
                    sl_price = round(entry_ltp - sl_pts, 2)
                    action_label = "MARKET UP ➔ BUY ATM CE" if market_trend == "BULLISH" else "MARKET DOWN ➔ BUY ATM PE"
                    
                    msg = (
                        f"🚨 *SENSEX ATM SIGNAL ({score}/100)*\n"
                        f"ATM Strike: `{atm_strike}`\n"
                        f"Action: *{action_label}*\n"
                        f"ATM Premium: *₹{entry_ltp}*\n"
                        f"🎯 Target (1:2.2): *₹{tgt_price}* (+{tgt_pts} pts)\n"
                        f"🛑 SL: *₹{sl_price}* (-{sl_pts} pts)\n"
                        f"Trigger on: `{name}` | dOI: {do:+} | Vol: {vol_ratio}x"
                        f"\nMissing: {missing_txt}"

                    )
                    print(msg)
                    send_telegram(msg)
                    active_trades[atm_token] = {"entry": entry_ltp, "sl_pts": sl_pts, "tgt_pts": tgt_pts, "time": now, "max_pts": 0.0, "be_active": False, "trig_token": token, "init_do": do, "ask_streak": 0}

           
                 

        
  

                    last_alert_time[token] = now
                    last_alert_time[atm_token] = now

def monitor_spot(api, sws):
    global api_client
    api_client = api

    global current_atm, token_to_name
    sub_atm = current_atm
    while True:
        time.sleep(60)
        try:
            sp = api.ltpData("BSE", "SENSEX", "99919000")["data"]["ltp"]
            na = round(sp / 100) * 100
            current_atm = na
            if abs(na - sub_atm) >= 300:
                old = list(token_to_name.keys())
                if old: sws.unsubscribe("s_corr", 3, [{"exchangeType": 4, "tokens": old}])
                history.clear()
                
                latest_ltp.clear()
                live_ticks.clear()


                ns = get_strikes_for_atm(na)
                token_to_name = {v: k for k, v in ns.items()}
                sub_atm = na
                sws.subscribe("s_corr", 3, [{"exchangeType": 4, "tokens": list(ns.values())}])
                send_telegram(f"AUTO-REBALANCE Spot:{sp} New:{list(ns.keys())}")
        except Exception as e:
            print("Rebal Err:", e)

import csv

def send_telegram_file(file_path, caption=""):
    try:
        url = "https://api." + f"telegram.org/bot{BOT_TOKEN}/sendDocument"


        with open(file_path, "rb") as f:
            requests.post(url, data={"chat_id": CHAT_ID, "caption": caption}, files={"document": f}, timeout=20)
        print("Report CSV Sent!")
    except Exception as e:
        print("CSV Send Err:", e)

def market_xray_tracker(api):
    records = []
    sent_today = ""
    while True:
        time.sleep(180)
        try:
            ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
            cur_hm = ist_now.hour * 100 + ist_now.minute
            today_str = ist_now.strftime("%Y-%m-%d")

            if cur_hm >= 1535 and sent_today != today_str and len(records) > 0:
                fname = f"Sensex_Study_{today_str}.csv"
                with open(fname, "w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=records[0].keys())
                    writer.writeheader()
                    writer.writerows(records)
                send_telegram_file(fname, f"📊 *Sensex 3-Min X-Ray Report ({today_str})*\nTotal Snapshots: {len(records)}")
                sent_today = today_str
                records.clear()
                live_ticks.clear()
                if os.path.exists(fname):
                    os.remove(fname)
                continue

            if cur_hm < 920 or cur_hm > 1530:
                continue

            sp = round(api.ltpData("BSE", "SENSEX", "99919000")["data"]["ltp"], 2)
            atm = round(sp / 100) * 100
            ce_name, pe_name = f"{atm}_CE", f"{atm}_PE"
            ce_t = next((t for t, n in token_to_name.items() if n == ce_name), None)
            pe_t = next((t for t, n in token_to_name.items() if n == pe_name), None)

            ce_d = live_ticks.get(ce_t, {})
            pe_d = live_ticks.get(pe_t, {})
            ce_doi = history.get(ce_t, {}).get("do", 0)
            pe_doi = history.get(pe_t, {}).get("do", 0)

            b_total = ce_d.get("bqty", 0) + pe_d.get("bqty", 0)
            s_total = ce_d.get("sqty", 0) + pe_d.get("sqty", 0)
            pressure = f"Buy:{round(b_total/max(1,s_total), 2)}x"

            state = "NORMAL"
            if len(records) >= 1:
                diff_3m = sp - records[-1]["Sensex_Spot"]
                if diff_3m <= -55: state = "SHARP_FALL"
                elif diff_3m >= 55: state = "SHARP_RISE"
                elif len(records) >= 4:
                    range_15m = max(r["Sensex_Spot"] for r in records[-4:]) - min(r["Sensex_Spot"] for r in records[-4:])
                    if range_15m <= 55: state = "SIDEWAYS_TRAP"
                    elif records[-2]["Market_State"] == "SHARP_FALL" and diff_3m >= 35: state = "BULL_REVERSAL"
                    elif records[-2]["Market_State"] == "SHARP_RISE" and diff_3m <= -35: state = "BEAR_REVERSAL"

            row = {
                "Time": ist_now.strftime("%H:%M:%S"),
                "Sensex_Spot": sp,
                "Market_State": state,
                "ATM_Strike": atm,
                "CE_LTP": ce_d.get("ltp", 0),
                "PE_LTP": pe_d.get("ltp", 0),
                "CE_dOI": ce_doi,
                "PE_dOI": pe_doi,
                "Order_Pressure": pressure,
                "After_9Min_Spot_Move": "Pending",
                "After_9Min_Result": "Pending"
            }
            records.append(row)

            if len(records) >= 4:
                old = records[-4]
                move = round(sp - old["Sensex_Spot"], 2)
                old["After_9Min_Spot_Move"] = f"{move:+}"
                if move >= 45: old["After_9Min_Result"] = "CE_PROFIT_MOVE"
                elif move <= -45: old["After_9Min_Result"] = "PE_PROFIT_MOVE"
                else: old["After_9Min_Result"] = "SIDEWAYS_NO_MOVE"

        except Exception as e:
            print("XRay Err:", e)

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
        threading.Thread(target=market_xray_tracker, args=(api,), daemon=True).start()

    sws.on_open,sws.on_data,sws.on_error=on_open,on_data,lambda w,e:print("WS Err:",e)
    sws.connect()

if __name__=="__main__": start_bot()
