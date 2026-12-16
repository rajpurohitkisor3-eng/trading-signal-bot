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

def check_trade_status(name, token, ltp, now):
    if token not in active_trades:
        return
    tr = active_trades[token]
    elapsed = int(now - tr["time"])
    mins, secs = divmod(elapsed, 60)
    t_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
    
    pts = round(ltp - tr["entry"], 2)
    if pts > tr["max_pts"]:
        tr["max_pts"] = pts
        
    total = stats["wins"] + stats["losses"]
    
    if pts >= tr["tgt_pts"]:
        stats["wins"] += 1
        wr = round((stats["wins"] / (total + 1)) * 100, 1)
        msg = (
            f"🎯 *TARGET HIT! (+{pts} pts | 1:2.2)*\n"
            f"Buy Strike: `{name}`\n"
            f"Entry: ₹{tr['entry']} ➔ Exit: ₹{ltp}\n"
            f"Time: *{t_str}* | Score: *{stats['wins']}W / {stats['losses']}L ({wr}% Win)*"
        )
        print(msg)
        send_telegram(msg)
        del active_trades[token]
        
    elif pts <= -tr["sl_pts"]:
        stats["losses"] += 1
        wr = round((stats["wins"] / (total + 1)) * 100, 1)
        msg = (
            f"🛑 *SL HIT ({pts} pts)*\n"
            f"Buy Strike: `{name}`\n"
            f"Entry: ₹{tr['entry']} ➔ Exit: ₹{ltp}\n"
            f"Time: *{t_str}* (Max Peak: +{tr['max_pts']} pts)\n"
            f"Score: *{stats['wins']}W / {stats['losses']}L ({wr}% Win)*"
        )
        print(msg)
        send_telegram(msg)
        del active_trades[token]
        
    elif elapsed >= 600:
        msg = (
            f"⏳ *10m OVER (No Hit)*\n"
            f"Buy Strike: `{name}` | Net: {pts:+} pts (Max: +{tr['max_pts']})\n"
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
        
    check_trade_status(name, token, ltp, now)
    
    vol = data.get("volume_trade_for_the_day", 0)
    oi = data.get("open_interest", 0)
    bqty = data.get("total_buy_quantity", 1)
    sqty = data.get("total_sell_quantity", 1)
    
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
        
        spread = round(ask - bid, 2)
        if len(h["vl"]) < 2 or av == 0 or spread > 5.0:
            return
            
        ice = dv / max(1, sqty)
        if sqty >= 6 * bqty and ice < 0.10:
            return
            
        ss, cs, is_ice = 0, 0, False
        if do > 0: ss += 35
        elif do < 0: cs += 35
        if dv >= 2.5 * av: ss += 25; cs += 25
        elif dv >= 1.5 * av: ss += 15; cs += 15
        if ice >= 2.0 and dl <= 0: ss += 25; is_ice = True
        elif sqty >= 2.0 * bqty: ss += 20
        if bqty >= 2.0 * sqty: cs += 25
        if dl <= 0: ss += 15
        if dl > 0: cs += 15
        
        if now - last_alert_time.get(token, 0) < 300:
            return
            
        is_c = "CE" in name
        base_strike = name.split("_")[0]
        market_trend = None
        score = 0
        
        if ss >= 70:
            market_trend = "BEARISH" if is_c else "BULLISH"
            score = ss
        elif cs >= 70:
            market_trend = "BULLISH" if is_c else "BEARISH"
            score = cs
            
        if market_trend:
            target_strike = f"{base_strike}_CE" if market_trend == "BULLISH" else f"{base_strike}_PE"
            target_token = next((t for t, n in token_to_name.items() if n == target_strike), None)
            
            if target_token and target_token in history and target_token not in active_trades:
                entry_ltp = history[target_token]["l"]
                if entry_ltp > 0:
                    sl_pts, tgt_pts = get_dynamic_sl_tgt(entry_ltp)
                    tgt_price = round(entry_ltp + tgt_pts, 2)
                    sl_price = round(entry_ltp - sl_pts, 2)
                    action_label = "MARKET UP ➔ BUY CE" if market_trend == "BULLISH" else "MARKET DOWN ➔ BUY PE"
                    
                    msg = (
                        f"🚨 *SENSEX SIGNAL ({score}/100)*\n"
                        f"Strike: `{target_strike}`\n"
                        f"Action: *{action_label}*\n"
                        f"Premium: *₹{entry_ltp}*\n"
                        f"🎯 Target (1:2.2): *₹{tgt_price}* (+{tgt_pts} pts)\n"
                        f"🛑 SL: *₹{sl_price}* (-{sl_pts} pts)\n"
                        f"Trigger: `{name}` | dOI: {do:+} | Vol: {round(dv/av,1)}x"

                    )
                    print(msg)
                    send_telegram(msg)
                    active_trades[target_token] = {
                        "entry": entry_ltp,
                        "sl_pts": sl_pts,
                        "tgt_pts": tgt_pts,
                        "time": now,
                        "max_pts": 0.0
                    }
                    last_alert_time[token] = now
                    last_alert_time[target_token] = now





def monitor_spot(api,sws):
    global current_atm,token_to_name
    while True:
        time.sleep(60)
        try:
            sp=api.ltpData("BSE","SENSEX","99919000")["data"]["ltp"]
            na=round(sp/100)*100
            if abs(na-current_atm)>=300:
                old=list(token_to_name.keys())
                if old: sws.unsubscribe("s_corr",3,[{"exchangeType":4,"tokens":old}])
                ns=get_strikes_for_atm(na)
                token_to_name={v:k for k,v in ns.items()}
                current_atm=na
                sws.subscribe("s_corr",3,[{"exchangeType":4,"tokens":list(ns.values())}])
                send_telegram(f"AUTO-REBALANCE Spot:{sp} New:{list(ns.keys())}")
        except Exception as e: print("Rebal Err:",e)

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
