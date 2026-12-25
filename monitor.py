import feedparser
import time
import xml.etree.ElementTree as ET
from curl_cffi import requests
from datetime import datetime
import random
import re
import os

# --- 配置区 ---
TOKEN = os.getenv("TG_BOT_TOKEN")
CHAT_IDS = os.getenv("TG_CHAT_IDS", "").split(",")
CACHE_FILE = "seen_ids.txt"

SEC_HEADERS = {
    "User-Agent": "Academic Research Bot (fyzhaabx@umich.edu)",
    "Accept": "application/xml,text/html",
    "Host": "www.sec.gov"
}

YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

FEED_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=144&count=100&output=atom"

EXCLUDE_KEYWORDS = ["restricted stock", "option", "rsu", "psu", "exercise", "dividend", "exchange", "grant", 
                    "performance", "vesting", "ltip", "no consideration", "award", "compensation",
                    "charitable", "charity", "rollover", "gift", "class b", "tax", "bonus",
                    "retained", "indirectly acquired", "share transfer", "liquidating distribution", "estate",
                    "foundation", "in kind", "pro rata", "convert", "esop", "preferred stock", "preferred shares",
                    "business combination", "private shares", "consummation", "deed", "earnout", "espp", "employee stock purchase",
                    "transaction consideration", "trust", "co-trustee", "situs", "affiliated", "received in",
                    "distribution", "spac", "private transaction", "pre-ipo", "ipo", "initial public offering",
                    "conversion of preference shares", "401", "inheritance", "equity incentive plan", "stock purchase plan",
                    "disbursement", "stock plan", "reorganization", "10b5-1", "merger", "conversion", "services rendered", "for services",
                    "consulting", "advisory fee", "donation"]

# --- 丢弃原因统计（核查用）---
# 每次运行结束在日志里打印各道关卡拦了多少条，用于核查是不是某道关卡
# （尤其是 Yahoo 查不到代码）丢弃了太多。本字典只做计数，不影响推送逻辑。
DISCARD_STATS = {
    "10b5-1计划": 0,
    "取得方式排除词": 0,
    "卖出金额<2000万": 0,
    "市值<1亿": 0,
    "占比<=0.05%": 0,
    "Yahoo查不到代码": 0,
    "代码过长>5": 0,
    "代码含点": 0,
    "XML获取失败": 0,
    "解析异常": 0,
}

def send_telegram(message, target_id):
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {
        "chat_id": target_id.strip(),
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True 
    }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code == 200 and resp.json().get("ok"):
            return True
        print(f"向 {target_id} 发送失败: HTTP {resp.status_code}")
    except Exception as e:
        print(f"向 {target_id} 发送失败: {e}")
    return False

def get_ticker(company_name):
    try:
        clean_name = company_name.split(',')[0].split(' INC')[0].split(' CORP')[0]
        search_url = f"https://query2.finance.yahoo.com/v1/finance/search?q={clean_name}&quotesCount=1&newsCount=0"
        resp = requests.get(search_url, headers=YAHOO_HEADERS, impersonate="chrome120", timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            if data.get('quotes'): return data['quotes'][0]['symbol']
    except: pass
    return "N/A"

def get_xml_data(index_url):
    try:
        parent_url = index_url.rsplit('/', 1)[0]
        raw_xml_url = parent_url + '/primary_doc.xml'
        display_xml_url = parent_url + '/xsl144X01/primary_doc.xml'
        time.sleep(random.uniform(0.5, 0.8)) 
        resp = requests.get(raw_xml_url, headers=SEC_HEADERS, impersonate="chrome120", timeout=15)
        if resp.status_code == 200 and b"<?xml" in resp.content[:100]:
            return resp.content, display_xml_url
    except: pass
    return None, None

def check_and_parse(xml_content, display_url, pub_time_raw):
    """
    现在这个函数只负责返回核心数据内容，不含标题
    """
    try:
        root = ET.fromstring(xml_content)
        def get_v(tag):
            node = root.find(f".//{{*}}{tag}")
            return node.text if node is not None else ""

        if get_v("planAdoptionDate").strip():
            DISCARD_STATS["10b5-1计划"] += 1
            return None
        nature = get_v("natureOfAcquisitionTransaction").lower()
        if any(kw in nature for kw in EXCLUDE_KEYWORDS):
            DISCARD_STATS["取得方式排除词"] += 1
            return None
        
        try:
            market_value = float(get_v("aggregateMarketValue") or 0)
        except: market_value = 0
        if market_value < 20000000:
            DISCARD_STATS["卖出金额<2000万"] += 1
            return None

        dt = datetime.fromisoformat(pub_time_raw)
        pub_time_fmt = dt.strftime("%Y-%m-%d %H:%M:%S") + " ET"
        issuer = get_v("issuerName") or "未知"
        shares = float(get_v("noOfUnitsSold") or 0)
        outstanding = float(get_v("noOfUnitsOutstanding") or 0)
        # ADS/ADR 单位错配修正：卖出数量常为 ADS 口径、总股本为普通股口径，
        # 标题如 "ADS EACH REPRESENTING FOUR CLASS A ORDINARY SHARES" 须乘比例
        _title = get_v("securitiesClassTitle").lower()
        _words = {"one":1,"two":2,"three":3,"four":4,"five":5,"six":6,"eight":8,"ten":10,"twenty":20}
        _m = re.search(r"representing\s+(\d+|" + "|".join(_words) + r")\b", _title)
        shares_for_percent = shares
        if _m and ("ads" in _title or "adr" in _title or "depositary" in _title):
            _ratio = int(_m.group(1)) if _m.group(1).isdigit() else _words[_m.group(1)]
            shares_for_percent = shares * _ratio
        sell_percent = (shares_for_percent / outstanding * 100) if outstanding > 0 else 0
        if sell_percent <= 0.05:
            DISCARD_STATS["占比<=0.05%"] += 1
            return None
        ticker = get_ticker(issuer)
        # 如果无法获取 Ticker (N/A)，则直接丢弃该条记录
        if ticker == "N/A":
            DISCARD_STATS["Yahoo查不到代码"] += 1
            print(f"⚠️ Yahoo 查不到代码，丢弃: {issuer}", flush=True)
            return None
        if len(ticker) > 5:
            DISCARD_STATS["代码过长>5"] += 1
            return None
        if "." in  ticker:
            DISCARD_STATS["代码含点"] += 1
            return None
        seller = get_v("nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold") or "未知"
        rel = get_v("relationshipToIssuer") or "未知"

        # 核心数据模板（移除了标题行）
        item_msg = (
            f"🕒发布时间: {pub_time_fmt}\n"
            f"🏢公司: ${ticker} ({issuer})\n"
            f"💰总额: ${market_value:,.2f}\n"
            f"👤人名: {seller} ({rel})\n"
            f"📊股数: {shares:,.0f} 股\n"
            f"📉占总股本比例: {sell_percent:.4f}%\n"
            f"📝取得方式: {nature.upper()}\n"
            f"🔗<a href='{display_url}'>点击查看公告</a>"
        )
        return item_msg
    except Exception:
        DISCARD_STATS["解析异常"] += 1
        return None

def run():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r") as f:
            seen_ids = set(f.read().splitlines())
    else:
        seen_ids = set()

    current_batch_seen = set()
    hit_messages = []
    hit_ids = []
    new_ids = []

    try:
        resp = requests.get(FEED_URL, headers=SEC_HEADERS, impersonate="chrome120", timeout=30)
        feed = feedparser.parse(resp.content)
        
        for entry in feed.entries:
            acc_id = entry.link.split('/')[-2]
            if acc_id in seen_ids or acc_id in current_batch_seen: continue
            
            current_batch_seen.add(acc_id)
            xml_data, display_url = get_xml_data(entry.link)
            
            if xml_data:
                msg_content = check_and_parse(xml_data, display_url, entry.updated)
                if msg_content:
                    hit_messages.append(msg_content)
                    hit_ids.append(acc_id)
                else:
                    new_ids.append(acc_id)
            else:
                DISCARD_STATS["XML获取失败"] += 1

        # --- 核查备注：每次运行结束打印丢弃原因统计 ---
        # 用于判断是不是某道关卡（尤其是 Yahoo 查不到代码）拦了太多条。
        # 只打印到 workflow 日志，不发 Telegram。
        total_new = len(new_ids)
        stats_line = " | ".join(f"{k}:{v}" for k, v in DISCARD_STATS.items() if v > 0) or "无丢弃"
        print(f"🔍 核查：本轮新处理 {total_new} 份，推送 {len(hit_messages)} 条；丢弃原因：{stats_line}", flush=True)

        # --- 汇总编号逻辑 ---
        if hit_messages:
            header = "🚨<b>内部人士卖出警报 (Form 144)</b>\n\n"

            numbered_messages = []
            for i, msg in enumerate(hit_messages, 1):
                lines = msg.split("\n")
                first = f"{i}. {lines[0]}"
                rest = [f"   {line}" for line in lines[1:]]  # 3个空格，和“1. ”对齐
                numbered_messages.append("\n".join([first] + rest))

            separator = "\n\n"
            body = separator.join(numbered_messages)

            final_message = f"{header}{body}\n\n#InsiderTrading #Form144"
            
            # 超长处理
            send_ok = True
            if len(final_message) > 4000:
                # 若超长，先发标题，再发带编号的明细
                for cid in CHAT_IDS:
                    if cid.strip(): send_ok = send_telegram(header, cid) and send_ok
                for i, single_msg in enumerate(numbered_messages, 1):
                    send_text = single_msg + (f"\n\n##InsiderTrading Form144" if i == len(numbered_messages) else "")
                    for cid in CHAT_IDS:
                        if cid.strip(): send_ok = send_telegram(send_text, cid) and send_ok
            else:
                # 正常合并发送
                for cid in CHAT_IDS:
                    if cid.strip(): send_ok = send_telegram(final_message, cid) and send_ok
            if send_ok:
                new_ids.extend(hit_ids)
            else:
                print("⚠️ 推送失败，命中条目不标记已处理，下轮重试", flush=True)
            
            print(f"📊 本次运行汇总推送了 {len(hit_messages)} 条信号")

        if new_ids:
            with open(CACHE_FILE, "a") as f:
                for i in new_ids: f.write(i + "\n")
                
    except Exception as e:
        print(f"🚨 运行异常: {e}")

if __name__ == "__main__":
    run()
