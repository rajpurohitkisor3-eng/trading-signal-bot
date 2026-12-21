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

history,last_alert_time,token_to_name,current_atm,instruments_cache={},{},{},0,[]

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
    targets=[atm-200,atm-100,atm,atm+100,atm+200]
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
    mins, secs = divmod(elapsed, 60)
    t_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

    pts = round(ltp - tr["entry"], 2)
    if pts > tr["max_pts"]:
        tr["max_pts"] = pts

    if pts >= 15.0 and not tr.get("be_active"):
        tr["sl_pts"] = 0.0
        tr["be_active"] = True

    # --- नया: 1. Bid vs Ask दबाव चेक ---
    ratio = round(sqty / max(1, bqty), 2)
    if ratio >= 1.5:
        tr["ask_streak"] = tr.get("ask_streak", 0) + 1
    else:
        tr["ask_streak"] = 0
    is_bid_weak = (tr["ask_streak"] >= 3)

    # --- नया: 2. dOI रिवर्सल चेक ---
    init_do = tr.get("init_do", 0)
    trig_tok = tr.get("trig_token")
    curr_do = history.get(trig_tok, {}).get("do", init_do)
    is_doi_rev = False
    if init_do > 0 and curr_do < (init_do * 0.80):
        is_doi_rev = True
    elif init_do < 0 and curr_do > (init_do * 0.80):
        is_doi_rev = True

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

    # 2. नया: EARLY EXIT (कमज़ोर Bid-Ask या उल्टा dOI होने पर पूरा SL बचने के लिए)
    elif (is_bid_weak and is_doi_rev and pts <= -4.0) or (pts <= -12.0 and (is_bid_weak or is_doi_rev)):
        reason = f"Ask Heavy ({ratio}x)" if is_bid_weak else f"dOI Rev ({init_do}→{curr_do})"
        if is_bid_weak and is_doi_rev:
            reason = f"Ask ({ratio}x) + dOI Rev"
        stats["losses"] += 1
        wr = round((stats["wins"] / (total + 1)) * 100, 1)
        msg = (
            f"⚠️ *EARLY EXIT ({pts} pts)*\n"
            f"ATM Strike: `{name}`\n"
            f"Entry: ₹{tr['entry']} → Exit: ₹{ltp}\n"
            f"Reason: *{reason}* | Time: *{t_str}*\n"
            f"Score: *{stats['wins']}W / {stats['losses']}L ({wr}%)*"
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

    # 4. 10m OVER
    elif elapsed >= 600:
        msg = (
            f"⏳ *10m OVER (No Hit)*\n"
            f"ATM Strike: `{name}` | Net: *{pts} pts*\n"
            f"Score: *{stats['wins']}W / {stats['losses']}L*"
        )
        print(msg)
        send_telegram(msg)
        del active_trades[token]


def analyze_strike(name, token, data):
    now = time.time()
    ltp = data.get("last_traded_price", 0) / 100.0
    if ltp <= 0:
        return
        

    
    vol = data.get("volume_trade_for_the_day", 0)
    oi = data.get("open_interest", 0)
    bqty = data.get("total_buy_quantity", 1)
    sqty = data.get("total_sell_quantity", 1)
    check_trade_status(name, token, ltp, now, bqty, sqty)

    bid = data["best_5_buy_data"][0]["price"] / 100.0 if data.get("best_5_buy_data") else ltp
    ask = data["best_5_sell_data"][0]["price"] / 100.0 if data.get("best_5_sell_data") else ltp
    
    if token not in history:
        history[token] = {"t": now, "v": vol, "o": oi, "l": ltp, "vl": []}
        return
        
    h = history[token]
    if now - h["t"] >= 60:
        dv, do, dl = max(0, vol - h["v"]), oi - h["o"], ltp - h["l"]
        h["vl"].append(dv)
        if len(h["vl"]) > 10: h["vl"].pop(0)
        av = sum(h["vl"]) / len(h["vl"]) if h["vl"] else 1
        h["t"], h["v"], h["o"], h["l"] = now, vol, oi, ltp
        h["do"] = do

        # भारतीय समय (IST) के अनुसार सुबह 9:25 AM से दोपहर 2:55 PM तक ही नए सिग्नल
        ist_now = datetime.utcfromtimestamp(now + 19800)
        cur_hm = ist_now.hour * 100 + ist_now.minute
        if cur_hm < 925 or cur_hm > 1455:
            return
            
        spread = round(ask - bid, 2)
        if len(h["vl"]) < 2 or av == 0 or spread > 5.0:
            return
            
        ice = dv / max(1, sqty)
        if sqty >= 6 * bqty and ice < 0.10:
            return
            
        ss, cs, is_ice = 0, 0, False
        if do > 0: ss += 35
        elif do < 0 and dl > 0: cs += 35
        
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
            
        if market_trend:
            atm_strike = f"{current_atm}_CE" if market_trend == "BULLISH" else f"{current_atm}_PE"
            atm_token = next((t for t, n in token_to_name.items() if n == atm_strike), None)
            
            if atm_token and atm_token in history and atm_token not in active_trades:
                entry_ltp = history[atm_token]["l"]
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
                    )
                    print(msg)
                    send_telegram(msg)
           active_trades[atm_token] = {
            "entry": entry_ltp,
            "sl_pts": sl_pts,
            "tgt_pts": tgt_pts,
            "time": now,
            "max_pts": 0.0,
            "be_active": False,
            "trig_token": token,
            "init_do": do,
            "ask_streak": 0
        }
                 

        
  

                    last_alert_time[token] = now
                    last_alert_time[atm_token] = now

def monitor_spot(api, sws):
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
                ns = get_strikes_for_atm(na)
                token_to_name = {v: k for k, v in ns.items()}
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
