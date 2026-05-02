#!/usr/bin/env python3
"""
ChatBot Builder — Chatbase Clone
Train a chatbot on any website or text, get an embeddable widget
Includes Stripe payment plans
"""

import os, json, uuid, re
import anthropic
import stripe
import requests
from flask import Flask, request, jsonify, render_template, redirect, url_for
from flask_cors import CORS
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv("/home/jdwyer/fba_tools/.env")

app = Flask(__name__)
app.secret_key = os.urandom(24)
CORS(app)

client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

# ── Stripe Setup ───────────────────────────────────────────────────────────────
stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "sk_test_YOUR_KEY_HERE")

# Pricing plans — swap price IDs with your real Stripe price IDs
PLANS = {
    "hobby": {
        "name":       "Hobby",
        "price":      19,
        "bots":       2,
        "messages":   500,
        "features":   ["2 chatbots", "500 messages/month", "Embed on website", "Email support"],
        "price_id":   os.getenv("STRIPE_HOBBY_PRICE_ID", "price_hobby_placeholder"),
        "color":      "#6366f1",
    },
    "standard": {
        "name":       "Standard",
        "price":      49,
        "bots":       5,
        "messages":   2000,
        "features":   ["5 chatbots", "2,000 messages/month", "Remove branding", "Priority support"],
        "price_id":   os.getenv("STRIPE_STANDARD_PRICE_ID", "price_standard_placeholder"),
        "color":      "#a855f7",
    },
    "unlimited": {
        "name":       "Unlimited",
        "price":      99,
        "bots":       999,
        "messages":   10000,
        "features":   ["Unlimited chatbots", "10,000 messages/month", "White label", "Dedicated support"],
        "price_id":   os.getenv("STRIPE_UNLIMITED_PRICE_ID", "price_unlimited_placeholder"),
        "color":      "#10b981",
    },
}

# In-memory store (use a real DB in production — SQLite, PostgreSQL, etc.)
BOTS  = {}
USERS = {}   # email → {plan, bot_ids, message_count}

# ── Helpers ────────────────────────────────────────────────────────────────────

PRIORITY_KEYWORDS = ["pricing", "price", "menu", "event", "book", "private", "party",
                     "reservation", "rate", "plan", "offer", "package", "contact", "faq",
                     "about", "service", "hours", "location", "venue"]

def _extract_text(soup) -> str:
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n", strip=True)
    return re.sub(r'\n{3,}', '\n\n', text)

def scrape_website(url: str, max_chars: int = 20000) -> str:
    if not url.startswith("http"):
        url = "https://" + url
    from urllib.parse import urlparse, urljoin
    base = urlparse(url)
    base_origin = f"{base.scheme}://{base.netloc}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; ChatBotBuilder/1.0)"}

    visited = set()
    pages_text = []

    def fetch_page(target_url):
        if target_url in visited:
            return
        visited.add(target_url)
        try:
            resp = requests.get(target_url, headers=headers, timeout=10)
            soup = BeautifulSoup(resp.text, "html.parser")
            text = _extract_text(soup)
            if text.strip():
                pages_text.append(f"[Page: {target_url}]\n{text}")
            return soup
        except Exception:
            return None

    # Scrape the homepage and collect internal links
    soup = fetch_page(url)
    if not soup:
        return "Error scraping site."

    # Find internal links that match priority keywords
    candidate_links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        full = urljoin(base_origin, href)
        parsed = urlparse(full)
        if parsed.netloc != base.netloc:
            continue
        path_lower = parsed.path.lower()
        score = sum(1 for kw in PRIORITY_KEYWORDS if kw in path_lower)
        if score > 0:
            candidate_links.append((score, full))

    # Sort by relevance score, deduplicate, take top 6
    candidate_links.sort(reverse=True)
    seen = set()
    top_links = []
    for _, link in candidate_links:
        clean = link.split("?")[0].rstrip("/")
        if clean not in seen:
            seen.add(clean)
            top_links.append(link)
        if len(top_links) >= 6:
            break

    for link in top_links:
        fetch_page(link)

    combined = "\n\n".join(pages_text)
    if len(combined.strip()) < 200:
        return f"BLOCKED: The website blocked automated scraping (likely Cloudflare). Please paste your content as text instead."
    return combined[:max_chars]

# ── Pages ──────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/pricing")
def pricing():
    return render_template("pricing.html", plans=PLANS)

@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html", bots=BOTS)

# ── Stripe Checkout ────────────────────────────────────────────────────────────

@app.route("/checkout/<plan_key>", methods=["POST"])
def checkout(plan_key):
    """Create a Stripe checkout session for a plan."""
    plan = PLANS.get(plan_key)
    if not plan:
        return jsonify({"error": "Invalid plan"}), 400

    email = request.json.get("email", "")

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            mode="subscription",
            customer_email=email or None,
            line_items=[{
                "price":    plan["price_id"],
                "quantity": 1,
            }],
            success_url=request.host_url + f"success?plan={plan_key}&email={{CHECKOUT_SESSION_ID}}",
            cancel_url=request.host_url + "pricing",
            metadata={"plan": plan_key, "email": email},
        )
        return jsonify({"checkout_url": session.url})
    except Exception as e:
        # In dev/test mode without real Stripe keys, simulate success
        return jsonify({
            "checkout_url": None,
            "demo_message": f"Stripe not configured yet. In production this would charge ${plan['price']}/month for the {plan['name']} plan.",
            "plan": plan
        })

@app.route("/success")
def success():
    plan_key = request.args.get("plan", "hobby")
    plan = PLANS.get(plan_key, PLANS["hobby"])
    return render_template("success.html", plan=plan)

@app.route("/webhook", methods=["POST"])
def stripe_webhook():
    """Handle Stripe webhook events — upgrade/downgrade users."""
    payload = request.data
    sig_header = request.headers.get("Stripe-Signature", "")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except Exception:
        return jsonify({"error": "Invalid signature"}), 400

    if event["type"] == "checkout.session.completed":
        session_data = event["data"]["object"]
        email = session_data.get("customer_email", "")
        plan_key = session_data.get("metadata", {}).get("plan", "hobby")
        if email:
            USERS[email] = {
                "plan":          plan_key,
                "bot_ids":       [],
                "message_count": 0,
                "limit":         PLANS[plan_key]["messages"],
            }

    return jsonify({"status": "ok"})

# ── Bot Management ─────────────────────────────────────────────────────────────

@app.route("/create", methods=["POST"])
def create_bot():
    data        = request.json
    bot_name    = data.get("name", "My Chatbot")
    source_type = data.get("source_type", "url")
    source_url  = data.get("url", "")
    custom_text = data.get("text", "")
    bot_color   = data.get("color", "#6366f1")
    welcome_msg = data.get("welcome", "Hi! How can I help you today?")

    if source_type == "url" and source_url:
        content = scrape_website(source_url)
        source_label = source_url
    elif custom_text:
        content = custom_text[:15000]
        source_label = "Custom text"
    else:
        return jsonify({"error": "Provide a URL or text"}), 400

    if not content or content.startswith("Error") or content.startswith("BLOCKED"):
        return jsonify({"error": content or "No content found. Try pasting text instead."}), 400

    bot_id = str(uuid.uuid4())[:8]
    BOTS[bot_id] = {
        "id":      bot_id,
        "name":    bot_name,
        "source":  source_label,
        "content": content,
        "color":   bot_color,
        "welcome": welcome_msg,
        "history": [],
        "chars":   len(content),
        "msg_count": 0,
    }

    host = request.host_url.rstrip("/")
    return jsonify({
        "bot_id":     bot_id,
        "name":       bot_name,
        "chars":      len(content),
        "embed_url":  f"/chat/{bot_id}",
        "embed_code": f'<script src="{host}/widget.js" data-bot="{bot_id}"></script>',
    })

@app.route("/chat/<bot_id>")
def chat_page(bot_id):
    bot = BOTS.get(bot_id)
    if not bot:
        return "Bot not found", 404
    return render_template("chat.html", bot=bot)

@app.route("/api/chat/<bot_id>", methods=["POST"])
def chat_api(bot_id):
    bot = BOTS.get(bot_id)
    if not bot:
        return jsonify({"error": "Bot not found"}), 404

    user_msg = request.json.get("message", "").strip()
    if not user_msg:
        return jsonify({"error": "Empty message"}), 400

    history  = bot["history"][-6:]
    messages = [{"role": m["role"], "content": m["content"]} for m in history]
    messages.append({"role": "user", "content": user_msg})

    system_prompt = f"""You are a helpful customer support assistant for {bot['name']}.
You have been trained on the following content about this business:

---
{bot['content']}
---

RULES:
- Only answer questions based on the content above
- If you don't know the answer, say "I don't have that info — please contact us directly for help"
- Be friendly, concise, and helpful
- Never make up information not in the content
- Keep responses under 3 sentences unless truly needed"""

    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=500,
        system=[{"type": "text", "text": system_prompt,
                 "cache_control": {"type": "ephemeral"}}],
        messages=messages,
    )

    reply = response.content[0].text
    bot["history"].append({"role": "user",      "content": user_msg})
    bot["history"].append({"role": "assistant",  "content": reply})
    bot["msg_count"] += 1

    return jsonify({"reply": reply})

@app.route("/widget.js")
def widget_js():
    bot_id = request.args.get("data-bot", "")
    host   = request.host_url.rstrip("/")
    js = f"""
(function() {{
    var botId = document.currentScript.getAttribute('data-bot') || '{bot_id}';
    var iframe = document.createElement('iframe');
    iframe.src = '{host}/chat/' + botId;
    iframe.style.cssText = 'position:fixed;bottom:20px;right:20px;width:380px;height:550px;border:none;border-radius:16px;box-shadow:0 8px 32px rgba(0,0,0,0.2);z-index:9999;display:block;';
    document.body.appendChild(iframe);
}})();
"""
    return js, 200, {"Content-Type": "application/javascript"}

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"\n ChatBot Builder running at http://localhost:{port}")
    print(f" Pricing page:  http://localhost:{port}/pricing")
    print(f" Dashboard:     http://localhost:{port}/dashboard\n")
    app.run(host="0.0.0.0", port=port)
