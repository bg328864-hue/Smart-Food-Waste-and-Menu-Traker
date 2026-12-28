import streamlit as st
from supabase import create_client
import pandas as pd
from datetime import date, timedelta
from pathlib import Path

import os
import re
import json
import hashlib
from googleapiclient.discovery import build

import base64
from email.mime.text import MIMEText
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import Flow

# ---------------------------------------------------------
# Smart Food Waste & Menu Tracker
# A smart food management system to reduce food wastage
# ---------------------------------------------------------

st.set_page_config(
    page_title="Smart Food Waste & Menu Tracker",
    page_icon="🌱",
    layout="wide"
)

# ---------------------------------------------------------
# DATA STORAGE
# ---------------------------------------------------------

DATA_DIR = Path(__file__).parent / "ecoplate_data"
DATA_DIR.mkdir(exist_ok=True)

# CSV files
INVENTORY_FILE = DATA_DIR / "inventory.csv"
WASTE_FILE = DATA_DIR / "waste_log.csv"
REMINDERS_FILE = DATA_DIR / "reminders.csv"

# Inventory columns
INVENTORY_COLUMNS = [
    "id", "food", "category", "quantity", "unit",
    "expiry_date", "added_date"
]

# Waste log columns
WASTE_COLUMNS = [
    "date", "food", "category", "quantity", "unit", "reason"
]

# Reminder columns
REMINDER_COLUMNS = [
    "id",
    "task",
    "due_date",
    "due_time",
    "status",
    "created_date",
    "email_sent",
    "whatsapp_sent"
]
  
# Supabase connection
@st.cache_resource
def get_supabase_client():
    try:
        supabase_url = st.secrets["SUPABASE_URL"]
        supabase_key = st.secrets["SUPABASE_SECRET_KEY"]
        return create_client(supabase_url, supabase_key)
    except Exception as e:
        st.error(f"Supabase connection failed: {e}")
        return None

supabase = get_supabase_client()

def load_data(file_path, columns):
    """Load a CSV file, or return an empty table with the expected columns."""
    if file_path.exists():
        try:
            df = pd.read_csv(file_path)
            for column in columns:
                if column not in df.columns:
                    df[column] = ""
            return df[columns]
        except Exception:
            st.warning(f"Could not read {file_path.name}. Starting with an empty table.")
    return pd.DataFrame(columns=columns)


def save_data(df, file_path):
    """Save a table to the project's local data folder."""
    df.to_csv(file_path, index=False)


def next_id(df):
    if df.empty or "id" not in df.columns:
        return 1
    numeric_ids = pd.to_numeric(df["id"], errors="coerce").dropna()
    return int(numeric_ids.max()) + 1 if not numeric_ids.empty else 1


def safe_number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0

def create_reminder(task, due_date, due_time):
    """Create and save a reminder."""
    global reminders

    new_reminder = {
        "id": next_id(reminders),
        "task": task,
        "due_date": due_date,
        "due_time": due_time,
        "status": "Pending",
        "created_date": pd.Timestamp.now(),
        "email_sent": False,
        "whatsapp_sent": False
    }

    reminders = pd.concat(
        [reminders, pd.DataFrame([new_reminder])],
        ignore_index=True
    )

    save_reminders(reminders)


# ---------------------------------------------------------
# REMINDER MANAGEMENT FUNCTIONS
# ---------------------------------------------------------

def load_reminders():
    """Load reminders from Supabase."""
    try:
        if supabase is None:
            return load_data(REMINDERS_FILE, REMINDER_COLUMNS)

        response = supabase.table("reminders").select("*").order("id").execute()

        if response.data:
            return pd.DataFrame(response.data, columns=REMINDER_COLUMNS)

        return pd.DataFrame(columns=REMINDER_COLUMNS)

    except Exception as e:
        st.error(f"Could not load reminders from Supabase: {e}")
        return load_data(REMINDERS_FILE, REMINDER_COLUMNS)


def save_reminders(reminders):
    """Save reminders to Supabase."""
    try:
        if supabase is None:
            save_data(reminders, REMINDERS_FILE)
            return

        records = reminders.copy()
        records = records.where(pd.notna(records), None)
        supabase.table("reminders").upsert(
            records.to_dict(orient="records")
        ).execute()

    except Exception as e:
        st.error(f"Could not save reminders to Supabase: {e}")
        save_data(reminders, REMINDERS_FILE)

inventory = load_data(INVENTORY_FILE, INVENTORY_COLUMNS)
waste = load_data(WASTE_FILE, WASTE_COLUMNS)

# Normalize date columns so comparisons work reliably.
if not inventory.empty:
    inventory["expiry_date"] = pd.to_datetime(
        inventory["expiry_date"], errors="coerce"
    ).dt.date
    inventory["added_date"] = pd.to_datetime(
        inventory["added_date"], errors="coerce"
    ).dt.date

if not waste.empty:
    waste["date"] = pd.to_datetime(waste["date"], errors="coerce").dt.date

# ------------------------- Menu planning logic -------------------------

FOOD_ALIASES = {
    "tomatoes": "tomato", "potatoes": "potato", "carrots": "carrot",
    "onions": "onion", "bananas": "banana", "apples": "apple",
    "oranges": "orange", "yoghurt": "yogurt", "curd": "yogurt",
    "lentils": "dal", "lentil": "dal", "daal": "dal", "dhal": "dal",
    "carrot": "carrot", "peas": "peas",
}

MENU_RECIPES = [
    ("Vegetable Rice", {"rice", "carrot", "peas", "onion"},
     "Cook the rice. Cook the vegetables separately, then mix together."),
    ("Potato Curry", {"potato", "tomato", "onion"},
     "Cook potatoes with tomatoes, onions and suitable seasoning."),
    ("Tomato Pasta", {"pasta", "tomato"},
     "Cook pasta according to the package and mix with cooked tomato sauce."),
    ("Fruit Salad", {"apple", "banana", "orange"},
     "Wash and prepare the available fruits, then combine them."),
    ("Banana Smoothie", {"banana", "milk"},
     "Blend banana with milk and serve fresh."),
    ("Dal Rice", {"rice", "dal"},
     "Cook dal and rice according to their package instructions, then serve together."),
    ("Cheese Sandwich", {"bread", "cheese", "tomato"},
     "Prepare the tomato and cheese filling and place it between bread slices."),
    ("Oatmeal", {"oats", "milk"},
     "Cook oats with milk according to the package instructions."),
]


def food_words(name):
    if pd.isna(name):
        return set()
    words = re.findall(r"[a-z]+", str(name).lower())
    return {FOOD_ALIASES.get(word, word) for word in words}


def plan_menu(stock, today):
    """Return usable rows, skipped rows and ranked recipe matches without saving data."""
    usable, skipped, available, soon = [], [], set(), set()
    for _, row in stock.iterrows():
        name = "" if pd.isna(row.get("food")) else str(row.get("food")).strip()
        quantity = pd.to_numeric(row.get("quantity"), errors="coerce")
        expiry = pd.to_datetime(row.get("expiry_date"), errors="coerce")
        if not name or pd.isna(quantity) or quantity <= 0 or pd.isna(expiry):
            skipped.append(name or "Unnamed item")
            continue
        days = (expiry.date() - today).days
        if days < 0:
            skipped.append(name)
            continue
        usable.append({"food": name, "quantity": quantity,
                       "unit": str(row.get("unit", "")),
                       "category": str(row.get("category", "Other")), "days_left": days})
        words = food_words(name)
        available.update(words)
        if days <= 3:
            soon.update(words)

    matches = []
    for name, ingredients, instructions in MENU_RECIPES:
        found = ingredients & available
        if found:
            matches.append({"name": name, "found": found,
                            "missing": ingredients - available,
                            "use_soon": found & soon, "instructions": instructions,
                            "score": len(found) / len(ingredients)})
    matches.sort(key=lambda m: (not m["missing"], len(m["use_soon"]), m["score"]), reverse=True)
    return usable, skipped, matches


# ------------------------- Sidebar -------------------------

st.sidebar.title("🌱 Smart Food Waste & Menu Tracker")
st.sidebar.caption("Smart Food Waste Management System")
page = st.sidebar.radio(
    "Navigate",
    [
        "Dashboard",
        "Food Inventory",
        "Expiry Tracker",
        "Reminders",
        "AI Assistant",
        "Smart Menu Planner",
        "Project Demo & Tests",
        "Waste Log",
        "About Project"
    ]
)

st.sidebar.divider()
st.sidebar.info(
    "Project tip: Add a few food items in Food Inventory first. "
    "The dashboard and menu planner will then use your data."
)


# ------------------------- Dashboard -------------------------

if page == "Dashboard":
    st.title("🌱 Smart Food Waste & Menu Tracker")
    st.caption("Project objective: help reduce avoidable food waste through inventory tracking, expiry reminders and meal planning.")
    with st.expander("How the project works"):
        st.write("1. Add food to inventory. 2. Review expiry dates. 3. Explore meal suggestions. 4. Log discarded food. 5. Review waste trends.")
        st.write("Use Project Demo & Tests for a sample walkthrough and repeatable checks.")
    st.write("Monitor food inventory, reduce waste, and make smarter meal plans.")

    today = date.today()

    total_items = len(inventory)
    total_quantity = (
        pd.to_numeric(inventory["quantity"], errors="coerce").fillna(0).sum()
        if not inventory.empty else 0
    )
    total_waste = (
        pd.to_numeric(waste["quantity"], errors="coerce").fillna(0).sum()
        if not waste.empty else 0
    )

    expiring_soon = 0
    expired_count = 0
    if not inventory.empty:
        days_left = inventory["expiry_date"].apply(
            lambda d: (d - today).days if pd.notna(d) else 99999
        )
        expiring_soon = int(((days_left >= 0) & (days_left <= 3)).sum())
        expired_count = int((days_left < 0).sum())

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Food items", total_items)
    c2.metric("Quantity in stock", f"{total_quantity:g}")
    c3.metric("Items expiring in 3 days", expiring_soon)
    c4.metric("Total quantity wasted", f"{total_waste:g}")
    # ---------------- Expiry Reminder Alert ----------------

    if not inventory.empty:
        reminder_items = inventory[
            inventory["expiry_date"].apply(
                lambda d: pd.notna(d)
                and 0 <= (d - today).days <= 3
            )
        ]

        if not reminder_items.empty:
            st.warning("⏰ Food items expiring within 3 days!")

            st.dataframe(
                reminder_items[
                    ["food", "quantity", "unit", "expiry_date"]
                ],
                use_container_width=True,
                hide_index=True
            )
        else:
            st.success("✅ No food items expiring within 3 days.")

    # ---------------- End Expiry Reminder Alert ----------------
    st.subheader("Expiry overview")
    if inventory.empty:
        st.info("Your inventory is empty. Add food items in the Food Inventory page.")
    else:
        overview = inventory.copy()
        overview["Days left"] = overview["expiry_date"].apply(
            lambda d: (d - today).days if pd.notna(d) else None
        )
        overview["Status"] = overview["Days left"].apply(
            lambda n: "Expired" if n is not None and n < 0
            else "Use soon" if n is not None and n <= 3
            else "Fresh"
        )
        st.dataframe(
            overview[["food", "category", "quantity", "unit",
                      "expiry_date", "Days left", "Status"]],
            use_container_width=True,
            hide_index=True
        )

    st.subheader("Food waste trend")
    if waste.empty:
        st.info("No waste entries yet. Record wasted food in the Waste Log page.")
    else:
        chart_data = waste.copy()
        chart_data["quantity"] = pd.to_numeric(
            chart_data["quantity"], errors="coerce"
        ).fillna(0)

        chart_data["date"] = pd.to_datetime(
            chart_data["date"], errors="coerce"
        )
        chart_data = chart_data.dropna(subset=["date"])

        daily = (
            chart_data.groupby("date")["quantity"]
            .sum()
            .sort_index()
        )

        st.bar_chart(daily)

# ------------------------- Reminders -------------------------

elif page == "Reminders":
    st.title("⏰ Food Reminders")

    reminders = load_reminders()

    st.subheader("➕ Add a Reminder")

    with st.form("add_reminder_form"):
        task = st.text_input("Reminder task", placeholder="Example: Check milk expiry")
        due_date = st.date_input("Reminder date", value=date.today())
        due_time = st.time_input("Reminder time")

        submitted = st.form_submit_button("Save Reminder")

        if submitted:
            if task.strip():
                create_reminder(task.strip(), due_date, due_time)
                st.success("Reminder saved successfully!")
                st.rerun()
            else:
                st.warning("Please enter a reminder task.")

    st.divider()
    st.subheader("📋 Your Saved Reminders")

    reminders = load_reminders()

    if reminders.empty:
        st.info("No reminders yet. Add your first reminder above.")
    else:
        for _, reminder in reminders.iterrows():
            with st.container(border=True):
                st.write(f"**{reminder['task']}**")
                st.write(f"Date: {reminder['due_date']}")
                st.write(f"Time: {reminder['due_time']}")
                st.write(f"Status: {reminder['status']}")

                if reminder["status"] == "Pending":
                    if st.button(
                        "Mark as Complete",
                        key=f"complete_reminder_{reminder['id']}"
                    ):
                        reminders.loc[
                            reminders["id"] == reminder["id"], "status"
                        ] = "Completed"
                        save_reminders(reminders)
                        st.success("Reminder completed!")
                        st.rerun()

# ------------------------- Food Inventory -------------------------

elif page == "Food Inventory":
    st.title("🧺 Food Inventory")
    st.write("Add food items you currently have and keep track of their expiry dates.")

    with st.form("add_food_form", clear_on_submit=True):
        st.subheader("Add a food item")
        col1, col2 = st.columns(2)
        food_name = col1.text_input("Food name", placeholder="Example: Tomatoes")
        category = col2.selectbox(
            "Category",
            ["Vegetables", "Fruits", "Dairy", "Grains", "Protein",
             "Bakery", "Canned food", "Other"]
        )
        col3, col4, col5 = st.columns(3)
        quantity = col3.number_input("Quantity", min_value=0.01, value=1.0, step=0.5)
        unit = col4.selectbox("Unit", ["kg", "g", "litre", "ml", "pieces", "packets"])
        expiry = col5.date_input("Expiry date", value=date.today() + timedelta(days=5))
        submitted = st.form_submit_button("Add to inventory")

        if submitted:
            if not food_name.strip():
                st.error("Please enter a food name.")
            else:
                new_row = {
                    "id": next_id(inventory),
                    "food": food_name.strip(),
                    "category": category,
                    "quantity": quantity,
                    "unit": unit,
                    "expiry_date": expiry,
                    "added_date": date.today()
                }
                inventory = pd.concat(
                    [inventory, pd.DataFrame([new_row])],
                    ignore_index=True
                )
                save_data(inventory, INVENTORY_FILE)
                st.success(f"{food_name.strip()} added successfully.")
                st.rerun()

    st.subheader("Current inventory")
    if inventory.empty:
        st.info("No food items have been added yet.")
    else:
        display_inventory = inventory.copy()
        display_inventory["expiry_date"] = display_inventory["expiry_date"].astype(str)
        display_inventory["added_date"] = display_inventory["added_date"].astype(str)
        st.dataframe(
            display_inventory[["id", "food", "category", "quantity",
                               "unit", "expiry_date"]],
            use_container_width=True,
            hide_index=True
        )

        item_ids = pd.to_numeric(inventory["id"], errors="coerce").dropna().astype(int).tolist()
        selected_id = st.selectbox("Select an item ID to remove", item_ids)
        if st.button("Remove selected item"):
            inventory = inventory[
                pd.to_numeric(inventory["id"], errors="coerce") != selected_id
            ].copy()
            save_data(inventory, INVENTORY_FILE)
            st.success("Item removed.")
            st.rerun()

# ------------------------- Expiry Tracker -------------------------

elif page == "Expiry Tracker":
    st.title("⏰ Expiry Date Tracker")
    st.write("Find food that should be used soon.")

    if inventory.empty:
        st.info("Add food items in Food Inventory to use the expiry tracker.")
    else:
        tracker = inventory.copy()
        today = date.today()
        tracker["days_left"] = tracker["expiry_date"].apply(
            lambda d: (d - today).days if pd.notna(d) else None
        )

        def expiry_status(days):
            if days is None:
                return "Date not set"
            if days < 0:
                return "Expired"
            if days == 0:
                return "Expires today"
            if days <= 3:
                return "Use soon"
            return "Fresh"

        tracker["status"] = tracker["days_left"].apply(expiry_status)
        tracker = tracker.sort_values("days_left", na_position="last")

        for _, row in tracker.iterrows():
            days = row["days_left"]
            label = f"{row['food']} — {row['quantity']} {row['unit']} — {row['expiry_date']}"
            if days is not None and days < 0:
                st.error(f"⚠️ {label} — expired {abs(days)} day(s) ago. Check food safety before use.")
            elif days == 0:
                st.warning(f"⏳ {label} — expires today.")
            elif days is not None and days <= 3:
                st.warning(f"⏳ {label} — {days} day(s) left. Consider using it soon.")
            else:
                st.success(f"✅ {label} — {row['status']}")

        st.caption(
            "The tracker is a reminder only. Always check food condition and "
            "follow food-safety guidance; do not use food just because it appears here."
        )
        
# ------------------------- AI Assistant -------------------------

elif page == "AI Assistant":
    import hashlib
    import json
    import streamlit.components.v1 as components
    from google.genai import types
    from google import genai

    st.title("🤖 Smart AI Assistant")

    st.write(
        "Chat naturally or use your voice to manage your food inventory."
    )
    
    def get_api_key():
        try:
            api_key = st.secrets.get("GEMINI_API_KEY", "")
            if api_key:
                return api_key
        except Exception:
            pass

        return os.getenv("GEMINI_API_KEY", "")
    
    if "ai_chat_history" not in st.session_state:
        st.session_state.ai_chat_history = []

    if "ai_last_audio_hash" not in st.session_state:
        st.session_state.ai_last_audio_hash = ""

    if "pending_food_action" not in st.session_state:
        st.session_state.pending_food_action = None

    speak_answers = st.toggle("🔊 Speak AI answers", value=True)

    inventory_context = (
        inventory[
            ["food", "category", "quantity", "unit", "expiry_date"]
        ].to_string(index=False)
        if not inventory.empty else "Inventory is empty."
    )

    waste_context = (
        waste[["date", "food", "quantity", "unit", "reason"]]
        .tail(20).to_string(index=False)
        if not waste.empty else "No waste records."
    )

    # Display previous conversation
    for entry in st.session_state.ai_chat_history:
        with st.chat_message(entry["role"]):
            st.markdown(entry["content"])

    prompt = st.chat_input(
        "Ask anything or say: Add rice 5 kg expiry 12-12-2026"
    )

    audio = st.audio_input("🎤 Speak your message")

    audio_hash = (
        hashlib.sha256(audio.getvalue()).hexdigest()
        if audio is not None else ""
    )

    new_voice = (
        audio is not None
        and audio_hash != st.session_state.ai_last_audio_hash
    )

    # Process typed or voice messages
    if prompt or new_voice:

        user_message = prompt if prompt else "🎤 Voice message"

        st.session_state.ai_chat_history.append({
            "role": "user",
            "content": user_message
        })

        api_key = get_api_key()

        if not api_key:
            answer = "Gemini API key is not configured."

        else:
            try:
                client = genai.Client(api_key=api_key)

                instructions = f"""
You are the AI assistant for a Smart Food Waste Tracker.

Understand the user's message. The message may be typed or audio.

If audio is provided:
- Listen carefully.
- Understand and transcribe the spoken message.
- Identify the language automatically.

SUPPORTED LANGUAGES:
Hindi, English, Kannada, Bhojpuri and Nepali.

FOOD INVENTORY COMMANDS:
- Add food to inventory.
- Understand food name.
- Understand quantity.
- Understand units.
- Understand expiry date.
- Identify the food category.

If the user requests adding food, return:
"type": "add_food"

For normal questions and conversations, return:
"type": "chat"

IMPORTANT:
- Never claim food was added unless the application confirms it.
- Never invent missing quantities or expiry dates.
- If required information is missing, ask the user.
- Convert dates to YYYY-MM-DD.
- Supported units: kg, g, litre, ml, pieces, packets.
- Categories: Vegetables, Fruits, Dairy, Grains,
  Protein, Bakery, Canned food, Other.
- If the food is rice, category should be Grains.

CURRENT DATE:
{date.today().isoformat()}

CURRENT INVENTORY:
{inventory_context}

RECENT WASTE:
{waste_context}

Return ONLY valid JSON in this format:

{{
  "type": "add_food or chat",
  "message": "Your reply in the user's language",
  "food": "",
  "category": "",
  "quantity": null,
  "unit": "",
  "expiry_date": ""
}}
"""

                contents = []

                for item in st.session_state.ai_chat_history[-7:-1]:
                    contents.append({
                        "role": (
                            "user" if item["role"] == "user"
                            else "model"
                        ),
                        "parts": [{"text": item["content"]}]
                    })

                user_parts = [{
                    "text": instructions + "\n\nUser message: " +
                    (
                        prompt if prompt else
                        "Listen to the attached audio and understand the request."
                    )
                }]

                if new_voice:
                    user_parts.append(
                        types.Part.from_bytes(
                            data=audio.getvalue(),
                            mime_type=audio.type or "audio/wav"
                        )
                    )

                contents.append({
                    "role": "user",
                    "parts": user_parts
                })

                response = client.models.generate_content(
                    model=os.getenv(
                        "GEMINI_MODEL",
                        "gemini-3.5-flash-lite"
                    ),
                    contents=contents
                )

                raw_answer = response.text or ""

                # Extract JSON safely
                raw_answer = raw_answer.strip()

                if raw_answer.startswith("```"):
                    raw_answer = re.sub(
                        r"^```(?:json)?\s*|\s*```$",
                        "",
                        raw_answer
                    )

                result = json.loads(raw_answer)

                if result.get("type") == "add_food":

                    food = str(result.get("food", "")).strip()
                    category = str(
                        result.get("category", "Other")
                    ).strip()

                    quantity = float(result.get("quantity") or 0)
                    unit = str(result.get("unit", "")).lower().strip()
                    expiry_text = str(
                        result.get("expiry_date", "")
                    ).strip()

                    valid_units = [
                        "kg", "g", "litre", "ml", "pieces", "packets"
                    ]

                    valid_categories = [
                        "Vegetables", "Fruits", "Dairy", "Grains",
                        "Protein", "Bakery", "Canned food", "Other"
                    ]

                    if (
                        not food
                        or quantity <= 0
                        or unit not in valid_units
                        or not expiry_text
                    ):
                        answer = (
                            "I need the food name, quantity, unit "
                            "and expiry date before adding this item. "
                            + str(result.get("message", ""))
                        )

                    else:
                        try:
                            expiry_date = date.fromisoformat(expiry_text)

                            if expiry_date < date.today():
                                answer = (
                                    "That expiry date is in the past. "
                                    "Please check the date before adding."
                                )

                            else:
                                if category not in valid_categories:
                                    category = "Other"

                                st.session_state.pending_food_action = {
                                    "food": food,
                                    "category": category,
                                    "quantity": quantity,
                                    "unit": unit,
                                    "expiry_date": expiry_date
                                }

                                answer = (
                                    "I understood your food addition request. "
                                    "Please review the details below and confirm."
                                )

                        except ValueError:
                            answer = (
                                "I could not understand the expiry date. "
                                "Please provide it in DD-MM-YYYY format."
                            )

                else:
                    answer = str(
                        result.get("message", "How can I help you?")
                    )

            except Exception as exc:
                answer = (
                    "I could not process your message. "
                    "Please try again. Technical detail: "
                    + str(exc)
                )

        with st.chat_message("assistant"):
            st.markdown(answer)

        st.session_state.ai_chat_history.append({
            "role": "assistant",
            "content": answer
        })

        if new_voice:
            st.session_state.ai_last_audio_hash = audio_hash

        if (
            speak_answers
            and answer
            and "Technical detail:" not in answer
        ):
            speech_text = json.dumps(answer, ensure_ascii=False)

            components.html(
                f"""
                <script>
                const message = {speech_text};
                const speech = new SpeechSynthesisUtterance(message);
                speech.lang = "hi-IN";
                window.speechSynthesis.cancel();
                window.speechSynthesis.speak(speech);
                </script>
                """,
                height=0
            )

    # Show confirmation before saving food
    pending = st.session_state.pending_food_action

    if pending:

        st.subheader("📝 Confirm Food Addition")

        st.write("Please check the information understood by AI:")

        st.write("**Food:**", pending["food"])
        st.write("**Category:**", pending["category"])
        st.write("**Quantity:**", pending["quantity"])
        st.write("**Unit:**", pending["unit"])
        st.write("**Expiry date:**", pending["expiry_date"])

        col1, col2 = st.columns(2)

        with col1:
            if st.button("✅ Confirm and Add", type="primary"):

                new_row = {
                    "id": next_id(inventory),
                    "food": pending["food"],
                    "category": pending["category"],
                    "quantity": pending["quantity"],
                    "unit": pending["unit"],
                    "expiry_date": pending["expiry_date"],
                    "added_date": date.today()
                }

                inventory = pd.concat(
                    [inventory, pd.DataFrame([new_row])],
                    ignore_index=True
                )

                save_data(inventory, INVENTORY_FILE)

                st.session_state.pending_food_action = None

                st.success(
                    f"✅ {pending['food']} added successfully!"
                )

                st.session_state.ai_chat_history.append({
                    "role": "assistant",
                    "content": (
                        f"✅ {pending['food']} "
                        f"({pending['quantity']} {pending['unit']}) "
                        "was successfully added to your inventory."
                    )
                })

                st.rerun()

        with col2:
            if st.button("❌ Cancel"):
                st.session_state.pending_food_action = None
                st.info("Food addition cancelled.")
                st.rerun()

    if st.button("🗑️ Clear Chat"):
        st.session_state.ai_chat_history = []
        st.session_state.ai_last_audio_hash = ""
        st.session_state.pending_food_action = None
        st.rerun()

    st.caption(
        "AI can understand voice and text commands. "
        "Food is saved only after your confirmation."
    )

# ------------------------- Smart Menu Planner -------------------------

elif page == "Smart Menu Planner":
    st.title("🍲 Smart Menu Planner")
    st.write("Objective: help use available food before it is wasted. Suggestions use a built-in recipe list.")
    usable, skipped, matches = plan_menu(inventory, date.today())
    if inventory.empty:
        st.info("Add food in Food Inventory to see suggestions.")
    elif not usable:
        st.warning("No items have a positive quantity and a valid, non-past expiry date.")
    else:
        st.subheader("Available ingredients")
        st.dataframe(pd.DataFrame(usable), hide_index=True)
        st.subheader("Suggested meals")
        if not matches:
            st.info("No built-in recipe matches these items yet. See the ideas below.")
        for match in matches:
            with st.expander(match["name"]):
                st.write("Available: " + ", ".join(sorted(match["found"])))
                if match["missing"]:
                    st.warning("Also needed: " + ", ".join(sorted(match["missing"])))
                else:
                    st.success("All listed ingredients are available.")
                if match["use_soon"]:
                    st.info("Use soon if safe: " + ", ".join(sorted(match["use_soon"])))
                st.write(match["instructions"])
        st.subheader("Ideas for each food")
        ideas = {"Fruits": "Consider a fruit bowl", "Vegetables": "Consider a vegetable side dish",
                 "Grains": "Consider a grain-based meal", "Dairy": "Consider a suitable breakfast or side dish",
                 "Protein": "Consider a protein-based dish", "Bakery": "Consider a suitable snack"}
        for item in usable:
            idea = ideas.get(item["category"], "Look for a suitable recipe using this food")
            st.write(f"**{item['food']}** — {idea}.")
    if skipped:
        st.caption("Excluded items with missing/invalid details or past expiry dates: " + ", ".join(skipped))
    st.caption("Check food condition, allergies and quantities. Matching does not verify serving sizes or food safety.")


# ------------------------- Project Demo & Tests -------------------------

elif page == "Project Demo & Tests":
    st.title("Project Demo & Tests")
    st.write("This demonstration uses sample data in memory. Your saved inventory and waste log stay unchanged.")
    today = date.today()
    sample = pd.DataFrame([
        {"food": "Rice", "quantity": 2, "unit": "kg", "category": "Grains", "expiry_date": today + timedelta(days=20)},
        {"food": "Tomatoes", "quantity": 1, "unit": "kg", "category": "Vegetables", "expiry_date": today + timedelta(days=2)},
        {"food": "Onions", "quantity": 1, "unit": "kg", "category": "Vegetables", "expiry_date": today + timedelta(days=10)},
        {"food": "Old milk", "quantity": 1, "unit": "litre", "category": "Dairy", "expiry_date": today - timedelta(days=1)},
    ])
    st.subheader("1. Problem and objective")
    st.write("Food can be forgotten until it expires. EcoPlate records food, highlights approaching dates and suggests meals using available ingredients.")
    st.subheader("2. Prototype walkthrough")
    st.write("Sample inventory")
    st.dataframe(sample, hide_index=True)
    usable, skipped, matches = plan_menu(sample, today)
    st.write("Usable items", len(usable))
    st.write("Excluded items", ", ".join(skipped) or "None")
    for match in matches:
        with st.expander(match["name"]):
            st.write("Available: " + ", ".join(sorted(match["found"])))
            st.write("Also needed: " + (", ".join(sorted(match["missing"])) or "None"))
            st.write("Use soon: " + (", ".join(sorted(match["use_soon"])) or "None"))
            st.write(match["instructions"])
    st.subheader("3. Automated checks")
    if st.button("Run sample tests"):
        empty = sample.iloc[0:0]
        _, _, empty_matches = plan_menu(empty, today)
        checks = [
            ("Empty inventory gives no recipes", not empty_matches),
            ("Expired food is excluded", "Old milk" in skipped and len(usable) == 3),
            ("Plural tomatoes matches tomato", "tomato" in food_words("Tomatoes")),
            ("Soon-expiring tomato is highlighted", any("tomato" in m["use_soon"] for m in matches)),
            ("Missing ingredients are identified", any("potato" in m["missing"] for m in matches)),
        ]
        st.dataframe(pd.DataFrame([{"Test": label, "Result": "PASS" if ok else "FAIL"}
                                   for label, ok in checks]), hide_index=True)
    st.subheader("4. Live demonstration")
    st.write("Open Food Inventory and add an item with a future expiry date. Show it in Expiry Tracker and Smart Menu Planner. Record a waste entry in Waste Log, then return to Dashboard to show the updated statistics.")
    st.caption("These sample checks cover menu logic. Test saving, reminders and the AI Assistant separately in the running app.")


# ------------------------- Waste Log -------------------------

elif page == "Waste Log":
    st.title("🗑️ Food Waste Log")
    st.write("Record food that was discarded to understand where waste happens.")
    with st.form("waste_form", clear_on_submit=True):
        col1, col2 = st.columns(2)

        wasted_food = col1.text_input(
            "Food wasted", placeholder="Example: Bread"
        )

        wasted_quantity = col2.number_input(
            "Quantity wasted", min_value=0.01, value=0.5, step=0.5
        )

        col3, col4 = st.columns(2)
        wasted_category = col3.selectbox(
            "Food Category",
            ["Grains", "Vegetables", "Fruits", "Dairy",
             "Meat", "Bakery", "Other"]
        )

        wasted_unit = col3.selectbox(
            "Unit", ["kg", "g", "litre", "ml", "pieces", "packets"],
            key="waste_unit"
        )

        reason = col4.selectbox(
            "Reason",
            ["Expired", "Too much prepared", "Spoiled", "Leftovers",
             "Damaged packaging", "Other"]
        )
        waste_date = st.date_input("Date", value=date.today())
        save_waste = st.form_submit_button("Save waste record")

        if save_waste:
            if not wasted_food.strip():
                st.error("Please enter the food name.")
            else:
                new_waste = {
                    "date": waste_date,
                    "food": wasted_food.strip(),
                    "category": wasted_category,
                    "quantity": wasted_quantity,
                    "unit": wasted_unit,
                    "reason": reason
                }
                waste = pd.concat(
                    [waste, pd.DataFrame([new_waste])],
                    ignore_index=True
                )
                save_data(waste, WASTE_FILE)
                st.success("Waste record saved.")
                st.rerun()

    st.subheader("Waste records")
    if waste.empty:
        st.info("No waste records yet.")
    else:
        st.dataframe(waste, use_container_width=True, hide_index=True)

        numeric_waste = pd.to_numeric(waste["quantity"], errors="coerce").fillna(0)
        st.metric("Total recorded quantity", f"{numeric_waste.sum():g}")
        reason_counts = waste["reason"].value_counts()
        st.subheader("Main reasons for waste")
        st.bar_chart(reason_counts)

        # Simple illustrative estimate. It assumes 2.5 kg CO2e per kg of food.
        # It is only a classroom demonstration and not a precise footprint.
        kg_rows = waste[waste["unit"].astype(str).str.lower().eq("kg")]
        kg_total = pd.to_numeric(kg_rows["quantity"], errors="coerce").fillna(0).sum()
        estimated_impact = kg_total * 2.5
        st.metric(
            "Illustrative emissions associated with logged kg",
            f"{estimated_impact:.2f} kg CO₂e",
            help="Demo assumption: 2.5 kg CO₂e per kg of discarded food. Actual impact varies by food type."
        )
        st.caption(
            "This environmental estimate is simplified for an academic demonstration. "
            "It is not a verified measurement."
        )

# ------------------------- About Project -------------------------

elif page == "About Project":
    st.title("📖About Smart Food Waste & Menu Tracker")
    st.write(
        "The Smart Food Waste & Menu Tracker is a student project designed to demonstrate how a simple "
        "digital system can help households, canteens, and small food businesses "
        "monitor food stocks and reduce avoidable food waste."
    )

    st.subheader("Problem statement")
    st.write(
        "Food may be wasted when people forget what they have, overlook expiry "
        "dates, prepare too much, or do not plan meals around available ingredients."
    )

    st.subheader("Objectives")
    st.markdown(
        """
        - Maintain a digital record of available food.
        - Highlight items that are close to their expiry dates.
        - Suggest simple meals using available ingredients.
        - Record the quantity and reasons for food waste.
        - Display basic charts to help users understand waste patterns.
        """
    )

    st.subheader("Technology used")
    st.markdown(
        """
        - **Python:** main programming language.
        - **Streamlit:** interactive web application.
        - **Pandas:** data handling and analysis.
        - **CSV files:** simple local data storage.
        """
    )

    st.subheader("Future improvements")
    st.markdown(
        """
        - Add user login and separate inventories.
        - Add barcode scanning for faster item entry.
        - Use a verified food database for more accurate expiry guidance.
        - Add more regional recipes and ingredient matching.
        - Connect to a properly validated environmental-impact dataset.
        """
    )

    st.info(
        "Data is saved locally in the 'ecoplate_data' folder beside this Python file. "
        "Keep that folder if you want to preserve your records."
    )

st.sidebar.divider()
st.sidebar.caption("EcoPlate AI | Student IDT Project")
