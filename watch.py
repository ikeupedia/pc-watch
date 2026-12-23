import asyncio, datetime, json, os, html, time
from pathlib import Path
import httpx
from mercapi import Mercapi
from mercapi.requests import SearchRequestData

ROOT = Path(__file__).parent
WATCH = json.loads((ROOT / "watchlist.json").read_text(encoding="utf-8"))
STATE_FILE = ROOT / "state.json"
STATE = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
STATE.setdefault("seen", {})
STATE.setdefault("fails", {})
STATE.setdefault("warned", {})
UA = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"}
FAIL_LIMIT = 10


def bunjang_items(data):
    out = []
    def walk(o):
        if isinstance(o, dict):
            if "pid" in o and "name" in o and "price" in o:
                out.append(o)
                return
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    return out


async def search_bunjang(client, q):
    r = await client.get(
        "https://api.bunjang.co.kr/api/search/v8/web/search",
        params={"q": q, "order": "date", "size": 60, "policyKey": "pw.product.keyword"},
        headers=UA,
        timeout=30,
    )
    r.raise_for_status()
    res = []
    for it in bunjang_items(r.json()):
        if it.get("status") not in (None, "SELLING"):
            continue
        up = it.get("updatedAt")
        if up:
            try:
                when = datetime.datetime.fromisoformat(up.replace("Z", "+00:00").split(".")[0].split("+")[0]).replace(tzinfo=datetime.timezone.utc)
                if datetime.datetime.now(datetime.timezone.utc) - when > datetime.timedelta(days=3):
                    continue
            except ValueError:
                pass
        img = (it.get("productImage") or "").replace("{res}", "300")
        res.append({
            "id": "bj-%s" % it["pid"],
            "site": "Bunjang",
            "title": it["name"],
            "price": "₩{:,}".format(int(it["price"])),
            "url": "https://m.bunjang.co.kr/products/%s" % it["pid"],
            "img": img,
        })
    return res


async def search_mercari(m, q):
    r = await m.search(
        q,
        sort_by=SearchRequestData.SortBy.SORT_CREATED_TIME,
        sort_order=SearchRequestData.SortOrder.ORDER_DESC,
        status=[SearchRequestData.Status.STATUS_ON_SALE],
    )
    res = []
    for it in r.items[:60]:
        res.append({
            "id": "mc-%s" % it.id_,
            "site": "Mercari",
            "title": it.name,
            "price": "¥{:,}".format(int(it.price)),
            "url": "https://jp.mercari.com/item/%s" % it.id_,
            "img": it.thumbnails[0] if it.thumbnails else "",
        })
    return res


def wanted(item, card):
    t = item["title"].lower()
    if any(w.lower() in t for w in card.get("exclude", [])):
        return False
    need = card.get("must", [])
    return all(any(alt.lower() in t for alt in w.split("|")) for w in need)


def send(subject, body_html, body_text):
    key, to = os.environ.get("RESEND_KEY"), os.environ.get("TO_EMAIL")
    if not key or not to:
        print("email skipped")
        return
    r = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": "Bearer " + key},
        json={"from": "IKEUpedia <mail@ikeupedia.com>", "to": to, "subject": subject, "html": body_html, "text": body_text},
        timeout=30,
    )
    print("email", r.status_code)


def page(head, intro, inner):
    return (
        '<div style="background:#f4f5f7;padding:32px 14px;font-family:Helvetica,Arial,sans-serif;color:#18181b">'
        '<div style="max-width:520px;margin:0 auto;background:#ffffff;border:1px solid #eceef2;border-radius:22px;padding:30px 26px">'
        '<table role="presentation" cellpadding="0" cellspacing="0"><tr><td><img src="https://ikeupedia.com/images/icon-192.png" width="48" height="48" alt="" style="display:block;border-radius:12px"></td><td style="padding-left:12px;font-size:20px;font-weight:800">IKEUpedia</td></tr></table>'
        '<h1 style="font-size:26px;line-height:1.2;margin:26px 0 8px">' + head + '</h1>'
        '<p style="font-size:16px;line-height:1.5;color:#55595f;margin:0 0 22px">' + intro + '</p>'
        + inner +
        '</div><p style="text-align:center;font-size:12px;color:#8a8e96;margin:18px 0 0">IKEUpedia · <a href="https://ikeupedia.com" style="color:#8a8e96">ikeupedia.com</a></p></div>'
    )


def listing(card, it):
    e = html.escape
    img = ('<img src="%s" width="96" alt="" style="display:block;width:96px;border-radius:10px">' % e(it["img"])) if it["img"] else ""
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background:#f4f5f7;border-radius:16px;margin-bottom:12px"><tr>'
        '<td style="padding:14px;width:96px;vertical-align:top">' + img + '</td>'
        '<td style="padding:14px 16px 14px 0;vertical-align:top;font-size:15px;line-height:1.45">'
        '<div style="font-size:12px;color:#8a8e96;text-transform:uppercase;letter-spacing:.08em">' + e(card["name"]) + ' · ' + e(it["site"]) + '</div>'
        '<div style="font-weight:700;margin:4px 0">' + e(it["title"]) + '</div>'
        '<div>' + e(it["price"]) + '</div>'
        '<a href="' + e(it["url"]) + '" style="display:inline-block;margin-top:10px;background:#18181b;color:#ffffff;text-decoration:none;font-weight:700;font-size:14px;padding:9px 16px;border-radius:10px">See listing</a>'
        '</td></tr></table>'
    )


async def main():
    found, ok, bad = [], set(), set()
    async with httpx.AsyncClient() as client:
        m = Mercapi()
        for card in WATCH:
            for site, qs, fn in (("Bunjang", card.get("bunjang", []), lambda q: search_bunjang(client, q)), ("Mercari", card.get("mercari", []), lambda q: search_mercari(m, q))):
                for q in qs:
                    try:
                        items = await fn(q)
                        ok.add(site)
                    except Exception as ex:
                        print(site, q, "failed:", ex)
                        bad.add(site)
                        continue
                    for it in items:
                        key = card["name"] + "|" + it["id"]
                        if key in STATE["seen"]:
                            continue
                        STATE["seen"][key] = int(time.time())
                        if wanted(it, card):
                            found.append((card, it))
                    await asyncio.sleep(2)
    for site in ("Bunjang", "Mercari"):
        if site in ok:
            if STATE["warned"].get(site):
                send("✅ %s checks are working again" % site, page("Hi Mae! ✅", "Good news: the %s checks are working again." % site, ""), "Hi Mae! The %s checks are working again." % site)
            STATE["fails"][site] = 0
            STATE["warned"][site] = False
        elif site in bad:
            STATE["fails"][site] = STATE["fails"].get(site, 0) + 1
            if STATE["fails"][site] >= FAIL_LIMIT and not STATE["warned"].get(site):
                send("⚠️ %s checks have stopped working" % site, page("Hi Mae! ⚠️", "The %s checks have failed %d times in a row, so new listings there might be missed for now. You'll get an email when they work again." % (site, FAIL_LIMIT), ""), "Hi Mae! The %s checks have stopped working for now." % site)
                STATE["warned"][site] = True
    if found:
        n = len(found)
        first_card = found[0][0]["name"]
        subject = "🔎 New listing: %s" % first_card if n == 1 else "🔎 %d new listings for your cards" % n
        intro = "A card you might be looking for just appeared. Check it out!" if n == 1 else "%d new listings just appeared for cards you might be looking for. Check them out!" % n
        inner = "".join(listing(c, it) for c, it in found)
        text = "Hi Mae!\n\n" + "\n\n".join("%s (%s)\n%s – %s\n%s" % (c["name"], it["site"], it["title"], it["price"], it["url"]) for c, it in found)
        send(subject, page("Hi Mae! 🔎", intro, inner), text)
    cutoff = int(time.time()) - 60 * 60 * 24 * 60
    STATE["seen"] = {k: v for k, v in STATE["seen"].items() if v >= cutoff}
    STATE_FILE.write_text(json.dumps(STATE, ensure_ascii=False, indent=0, sort_keys=True), encoding="utf-8")
    print("new:", len(found), "ok:", sorted(ok), "failed:", sorted(bad - ok))


asyncio.run(main())
