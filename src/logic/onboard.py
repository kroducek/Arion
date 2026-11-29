import discord
from discord.ext import commands
from discord import app_commands
import random
import asyncio
import os
import json
import functools
from contextvars import ContextVar
from collections.abc import Callable
from dataclasses import dataclass
import logging
from urllib.parse import unquote, urlsplit
from src.logic.stats import init_stats, STAT_LABELS

logger = logging.getLogger("onboard")

_ONBOARD_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
IMAGES_DIR = os.path.join(_ONBOARD_ROOT, "src", "assets", "onboard")

# Jednorázová diagnostika při startu — co je reálně nasazené
try:
    if os.path.isdir(IMAGES_DIR):
        logger.info("[onboard] IMAGES_DIR=%s OBSAH=%s", IMAGES_DIR, sorted(os.listdir(IMAGES_DIR)))
    else:
        _p = os.path.dirname(IMAGES_DIR)
        logger.warning("[onboard] IMAGES_DIR NEEXISTUJE: %s | %s obsahuje: %s",
                       IMAGES_DIR, _p, sorted(os.listdir(_p)) if os.path.isdir(_p) else "(neexistuje)")
except Exception:
    logger.exception("[onboard] diag obrázků")

_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

def _resolve_image(fname):
    """Najde reálný soubor podle jména bez ohledu na velikost písmen a příponu
    (např. 'main_aurionis.png' najde i 'main_aurionis.PNG' nebo 'arion_guild.jpg').
    Vrací (cesta, attachment_jméno) nebo (None, None)."""
    if not fname:
        return None, None
    stem = os.path.splitext(fname)[0].lower()
    try:
        for real in os.listdir(IMAGES_DIR):
            rstem, rext = os.path.splitext(real)
            if rstem.lower() == stem and rext.lower() in _IMG_EXTS:
                return os.path.join(IMAGES_DIR, real), f"{stem}{rext.lower()}"
    except FileNotFoundError:
        pass
    return None, None

def _attach(embed, fname):
    """Nastaví obrázek embedu z lokálního souboru a vrátí discord.File (nebo None)."""
    path, att = _resolve_image(fname)
    if path is None:
        logger.warning("[onboard] chybí obrázek: %s", fname)
        return None
    embed.set_image(url=f"attachment://{att}")
    return discord.File(path, filename=att)


async def _edit_tutorial_panel(interaction, *, deferred=False, **kwargs):
    """Keep the separate poster above the next text panel until new artwork arrives."""
    panels = kwargs.get("embeds")
    if panels is None and kwargs.get("embed") is not None:
        panels = [kwargs["embed"]]
    message = interaction.message
    if panels and message and message.embeds and not kwargs.get("attachments"):
        previous = message.embeds[0]
        poster_url = previous.image.url
        is_poster = len(message.embeds) > 1 and poster_url and not (previous.title or previous.description)
        if is_poster and not any(panel.image.url for panel in panels):
            url = urlsplit(poster_url)
            filename = unquote(url.netloc if url.scheme == "attachment" else url.path.rsplit("/", 1)[-1])
            attachment = next((file for file in message.attachments if file.filename == filename), None)
            if attachment is not None:
                poster = discord.Embed()
                poster.set_image(url=f"attachment://{attachment.filename}")
                kwargs.pop("embed", None)
                kwargs["embeds"] = [poster, *panels]
                kwargs["attachments"] = [attachment]
    if not deferred and any(isinstance(file, discord.File) for file in kwargs.get("attachments", ())):
        # Discord musí kliknutí potvrdit dřív, než začne nahrávání plakátu.
        await interaction.response.defer()
        deferred = True
    editor = interaction.edit_original_response if deferred else interaction.response.edit_message
    result = await editor(**kwargs)
    source = interaction.extras.get("tutorial_view")
    if source is not None and source is not kwargs.get("view"):
        source.stop()
    return result


async def _edit_tutorial_art(interaction, *, embed, image_name, view):
    poster = discord.Embed()
    image = _attach(poster, image_name)
    await _edit_tutorial_panel(
        interaction, embeds=[poster, embed] if image else [embed],
        view=view, attachments=[image] if image else [],
    )


from src.utils.json_utils import load_json, save_json, update_json
from src.database.characters import pkey, ensure_active, get_active_slot, get_char, character_id, use_slot
from src.database import db
from src.utils.paths import PLAYER_PERKS, SILVER

# ── Konfigurace ───────────────────────────────────────────────────────────────

ROLE_DOBRODRUH_F3_ID = 1476056192643104768
from src.utils.paths import PROFILES as DATA_FILE, ECONOMY as ECONOMY_FILE, TUTORIAL_MSG as TUTORIAL_MSG_FILE
from src.database.profiles import load_items
from src.logic.economy import COIN_SILVER
from src.utils.admin_gate import admin_only, local_admin

TUTORIAL_CHANNEL_ID = 1476045697496252607
COIN                 = "<:goldcoin:1490171741237018795>"

# Obrázky
URL_PLAKAT_HVEZDA = "main_aurionis.png"
URL_RECAP_ALICE = "recap_alice.png"
URL_RECAP_VLADCE = "recap_gabriel.png"
URL_RECAP_REINHARD = "recap_reinhard.png"
URL_ARION_ENCOUNTER = "arion_guild.png"
URL_TUTORIAL_END = "tutorial_end.png"

# ── Destinace ─────────────────────────────────────────────────────────────────

DESTINATIONS = {
    "lumenie": {
        "emoji": "🏰",
        "name":  "Lumenie",
        "desc":  "Město začátků. Každý slavný dobrodruh napsal první řádek svého příběhu zrovna tady. Dominuje mu **katedrála světla** a kamenný most přes řeku **Auriel**, symbol naděje a řádu. Domov nejvyššího paladina **Reinharda** a jeho bratrstva paladinů a rytířů. Lumenie nyní prochází krizí.",
        "color": 0x3498db,
        "image": "lumenie.png",
    },
    "aquion": {
        "emoji": "🌊",
        "name":  "Aquion",
        "desc":  "Největší obchodní město Aurionisu, postavené na síti kanálů a plovoucích plošin. Říká se, že tady se dá koupit cokoliv: pravda i lež. Klášter mágů vody střeží rovnováhu sil a prakticky řídí celou ekonomickou situaci Kalexie.",
        "color": 0x1abc9c,
        "image": "aquion.png",
    },
    "draci_skala": {
        "emoji": "🏔️",
        "name":  "Dračí skála",
        "desc":  "Mladé město vytesané do útesů vyhaslé sopky, kde vládne **Alice Aurelion** — samozvaná královna s darem dračí řeči. Její draci krouží nad hradbami a každý nový příchozí si musí vybrat: věrně sloužit, nebo odejít.",
        "color": 0xe74c3c,
        "image": "draci_skala.png",
    },
}

# ── Loadouty (tutorial) ────────────────────────────────────────────────────────

LOADOUTS = {
    "crossbow": {
        "emoji": "🎯",
        "name": "Kuše",
        "desc": "Střelec s kuší",
        "items": [("mala_kuse", 1), ("obycejna_sipka", 10), ("stredni_lektvar_zivota", 1), ("brasna", 1)],
        "perk": "aim",
    },
    "daggers": {
        "emoji": "🔪",
        "name": "Dýky",
        "desc": "Hbitý zabiják s dýkami a uměním plížení",
        "items": [("nuz", 1), ("mala_dyka", 1), ("brasna", 1), ("stredni_lektvar_zivota", 1)],
        "perk": "stealth_1",
    },
    "one_handed": {
        "emoji": "🗡️",
        "name": "Meč",
        "desc": "Klasický bojovník s jednoruční zbraní",
        "items": [("stary_mec", 1), ("brasna", 1), ("stredni_lektvar_zivota", 1)],
        "perk": "light_weapons",
    },
    "wand": {
        "emoji": "🪄",
        "name": "Magická hůlka",
        "desc": "Čaroděj ovládající runovou magii hůlkou",
        "items": [("zakladni_hulka", 1), ("brasna", 1), ("stredni_lektvar_mana", 1)],
        "perk": "runes",
    },
    "scrolls": {
        "emoji": "📜",
        "name": "Magické svitky",
        "desc": "Sesilatel kouzel ze svitků",
        "items": [("svitek_ohnivy_sip", 2), ("svitek_ledovy_blok", 2), ("svitek_slabeho_uzdraveni", 2), ("svitek_jedovy_osten", 2), ("brasna", 1), ("stredni_lektvar_mana", 1)],
        "perk": "runes",
    },
    "two_handed": {
        "emoji": "⚔️",
        "name": "Obouruční meč",
        "desc": "Silný bojovník s obouruční zbraní",
        "items": [("stary_obourucni_mec", 1), ("brasna", 1), ("stredni_lektvar_zivota", 1)],
        "perk": "heavy_weapons",
    },
    "bow": {
        "emoji": "🏹",
        "name": "Luk",
        "desc": "Lukostřelec s lukem a šípy",
        "items": [("maly_luk", 1), ("obycejny_sip", 10), ("brasna", 1), ("stredni_lektvar_zivota", 1)],
        "perk": "aim",
    },
}


_loadout_items_db = load_items


def _perk_name(perk_id: str) -> str:
    try:
        from src.core.dnd.perks import load_perks
        return load_perks().get(perk_id, {}).get("name", perk_id)
    except Exception:
        return perk_id


# ── Databáze ──────────────────────────────────────────────────────────────────

def update_profile(user_id, **kwargs):
    user_id = pkey(user_id)
    def change(data):
        data.setdefault(user_id, {"rank": "F3"}).update(kwargs)

    update_json(DATA_FILE, change)


def add_gold(user_id: int, amount: int):
    uid  = pkey(user_id)
    data = load_json(ECONOMY_FILE, default={})
    data[uid] = data.get(uid, 0) + amount
    save_json(ECONOMY_FILE, data)

def add_registered_item_to_profile(profile: dict, item_id: str, qty: int = 1) -> None:
    inventory = profile.setdefault("inventory", [])
    for entry in inventory:
        if entry.get("type") == "registered" and entry.get("id") == item_id:
            entry["qty"] = entry.get("qty", 1) + qty
            return
    inventory.append({"type": "registered", "id": item_id, "qty": qty})



# ══════════════════════════════════════════════════════════════════════════════
# KROK 1 — Volání Hvězdy
# ══════════════════════════════════════════════════════════════════════════════

# ═════════════════════════════════════════════════════════════
# ZNOVUPOUŽITELNÉ STAVEBNÍ BLOKY TUTORIÁLU (beat + dialog s volbami)
# ═════════════════════════════════════════════════════════════

# Plakát Aurionis: Act II (pozn.: Discord CDN URL s ?ex=... expiruje — ideálně přehostit)
URL_PLAKAT_ACT2 = "plakat_hao.png"

URL_PLAKAT_ALICE = "plakat_vladce_stinu.png"
URL_PLAKAT_AURELION = "plakat_posledni_aurelion.png"
ARION_COLOR = 0xb87333  # bronz — Arionina barva


def _arion_reply_embed(text: str, title: str = "🐱  Arion") -> discord.Embed:
    """Jednotný vzhled Arioniny repliky v dialogu."""
    e = discord.Embed(title=title, description=text, color=ARION_COLOR)
    e.set_footer(text="⭐ Aurionis")
    return e


_tutorial_character = ContextVar("tutorial_character", default=None)


def tutorial_identity(uid):
    slot = get_active_slot(uid)
    return uid, slot, character_id(uid, slot)


async def check_tutorial_identity(interaction, identity):
    if identity is not None and identity != tutorial_identity(interaction.user.id):
        await interaction.response.send_message(
            "Přepni na původní postavu nebo spusť nový tutoriál.", ephemeral=True)
        return False
    _tutorial_character.set(identity)
    return True


class TutorialModal(discord.ui.Modal):
    def __init__(self, *, source_view, **kwargs):
        super().__init__(**kwargs)
        self.source_view = source_view
        self.identity = _tutorial_character.get()

    async def interaction_check(self, interaction):
        return await check_tutorial_identity(interaction, self.identity)

    async def on_submit(self, interaction):
        await self.source_view.run_action(interaction, self.submit)


class TutorialView(discord.ui.View):
    """Přenese identitu postavy mezi kroky tutoriálu."""
    def __init__(self, *, identity=None, **kwargs):
        super().__init__(**kwargs)
        self.identity = identity if identity is not None else _tutorial_character.get()
        self._busy = False
        # The persistent public launcher is shared by all players.
        if self.timeout is not None:
            for item in self.children:
                self._guard_item(item)

    def add_item(self, item):
        super().add_item(item)
        self._guard_item(item)
        return self

    def _guard_item(self, item):
        callback = item.callback

        async def guarded(interaction):
            await self.run_action(interaction, callback)

        item.callback = guarded

    async def run_action(self, interaction, callback):
        if self._busy or self.is_finished():
            await interaction.response.defer()
            return
        self._busy = True
        interaction.extras["tutorial_view"] = self
        try:
            await callback(interaction)
        finally:
            self._busy = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        self.message = interaction.message
        return await check_tutorial_identity(interaction, self.identity)

    async def on_timeout(self) -> None:
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        msg = getattr(self, "message", None)
        if msg is not None:
            try:
                await msg.edit(content="⏳ *Vypršel čas nečinnosti — spusť tutorial znovu.*", view=self)
            except Exception:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        logger.exception("[onboard] chyba ve view (%s): %s", type(item).__name__, error)
        text = "⚠️ Něco se pokazilo. Zkus to prosím znovu — nebo spusť tutorial znovu."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except Exception:
            pass


class StoryBeatView(TutorialView):
    """Vizuální beat (obrázek/text) + jediné tlačítko → on_continue(interaction)."""
    def __init__(self, on_continue, *, label="Pokračovat", emoji="▶️"):
        super().__init__(timeout=1800)
        self._on_continue = on_continue
        self.go.label = label
        self.go.emoji = emoji

    @discord.ui.button(label="Pokračovat", style=discord.ButtonStyle.primary, emoji="▶️")
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._on_continue(interaction)


class DialogChoiceView(TutorialView):
    """
    Dialog s volbami. choices = [(label, Arionova_odpověď)].
    Po kliknutí ukáže Arionovu reakci na danou volbu + view z next_view_factory().
    Volby konvergují do stejného pokračování (žádné větvení stavu).
    """
    def __init__(self, choices, next_view_factory, *, reply_title="🐱  Arion", next_views=None):
        super().__init__(timeout=1800)
        self._reply_title = reply_title
        for label, reply in choices:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            btn.callback = self._make_cb(reply, (next_views or {}).get(label, next_view_factory))
            self.add_item(btn)

    def _make_cb(self, reply, next_view_factory):
        async def cb(interaction: discord.Interaction):
            nxt = next_view_factory()
            if not reply:  # tichá volba → pokračuje rovnou (bez repliky)
                cont = getattr(nxt, "_on_continue", None)
                if cont is not None:
                    await cont(interaction)
                    return
            embed = _arion_reply_embed(reply, self._reply_title)
            await _edit_tutorial_panel(interaction, embed=embed, view=nxt)
        return cb


class TutorialPartOneView(TutorialView):
    def __init__(self, uid):
        super().__init__(timeout=1800, identity=tutorial_identity(uid))
        profile = load_json(DATA_FILE, default={}).get(pkey(uid), {})
        if not self._can_resume(profile):
            self.remove_item(self.resume)

    @staticmethod
    def _can_resume(profile):
        return (not profile.get("tutorial_completed") and profile.get("loadout_selected")
                and profile.get("destination") in DESTINATIONS)

    @discord.ui.button(label="Naslouchat hlasu", style=discord.ButtonStyle.primary, emoji="✨")
    async def listen(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Ochrana — hráč s dokončeným profilem nemůže spustit tutorial znovu
        uid = pkey(interaction.user.id)
        profile = load_json(DATA_FILE, default={}).get(uid, {})
        if profile.get("tutorial_completed"):
            return await interaction.response.send_message(
                "Tahle postava už tutoriál dokončila.", ephemeral=True)
        embed = discord.Embed(
            title="🌌 Aurionis: Act II",
            description=(
                "Svět se mění pod tíhou nových zkoušek.\n\n"
                "**Turnaj Hvězdy** byl vyhlášen a jeho vítěz si může přát úplně cokoliv.\n\n"
                "Mocní se pohybují ve stínech, zatímco slabí mizí beze stopy.\n\n"
                "Ti, kdo jsou zváni **Vyvolenými**, stojí na rozhraní mezi oběma světy.\n\n"
                "*Pravda byla odhalena, ale jaká ta pravda vlastně je?*\n\n"
                "-# Před startem si přečti lore v **#lore**. Na výběr perků a vybavení budeš mít čas.\n\n"
                "**Chceš si připomenout, co se stalo v Actu I?**"
            ),
            color=0x233554,
        )
        await _edit_tutorial_panel(interaction, embed=embed, view=ActSelectionView(), attachments=[])

    @discord.ui.button(label="Navázat na uložený postup", style=discord.ButtonStyle.secondary, emoji="↪️")
    async def resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        profile = load_json(DATA_FILE, default={}).get(pkey(interaction.user.id), {})
        if not self._can_resume(profile):
            await interaction.response.send_message("Tady už není na co navázat.", ephemeral=True)
            return
        destination = profile["destination"]
        portrait = profile.get("portrait_url")
        if profile.get("tutorial_world_entered"):
            await _show_arrival_intro(interaction, destination, portrait)
        else:
            await _show_arion_farewell(interaction, destination, portrait)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 2 — Rozcestník
# ══════════════════════════════════════════════════════════════════════════════

class ActSelectionView(TutorialView):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="Pokračovat", style=discord.ButtonStyle.success, emoji="⏩")
    async def old_player(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_destination_choice(interaction)

    @discord.ui.button(label="Připomenout Act I", style=discord.ButtonStyle.secondary, emoji="📖")
    async def new_player(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = RecapView(page=1)
        await view.show_page(interaction)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 3 — Rekapitulace (volitelné)
# ══════════════════════════════════════════════════════════════════════════════

class RecapView(TutorialView):
    def __init__(self, page=1):
        super().__init__(timeout=1800)
        self.page = page
        self._update_buttons()

    def _update_buttons(self):
        self.prev_page.disabled = (self.page == 1)
        self.next_page.disabled = (self.page == 3)

    def get_embed(self) -> discord.Embed:
        pages = {
            1: discord.Embed(
                title="Kapitola I 👑 Rozdělená koruna",
                description=(
                    "**Alice Aurelion** vznesla nárok na trůn Kalexie i ostatních říší. "
                    "Koluje v ní krev starého rodu a ovládá dar dračí řeči.\n\n"
                    "**Král Talias** ji odmítl uznat. Označil ji za lhářku a podvodnici "
                    "a teď shromažďuje vazaly a zbraně.\n\n"
                    "Aurionis stojí na hraně občanské války. Nad vším visí stín **Turnaje Hvězdy**."
                ),
                color=0xe74c3c,
            ),
            2: discord.Embed(
                title="Kapitola II 🛡️ Zrazená přísaha",
                description=(
                    "**Reinhard**, nejvyšší paladin a symbol cti a řádu, odložil insignii ochránce Kalexie. "
                    "Do **Turnaje Hvězdy** vstoupil sám za sebe.\n\n"
                    "*„Stanu se králem Hvězdy pro vás všechny.“*\n\n"
                    "Obrana Kalexie se zhroutila. Ti, kdo Reinhardovi věřili, zůstali bez odpovědí.\n\n"
                    "**Talias** zuří. Reinhard je pro něj stejný samozvanec jako Alice."
                ),
                color=0x3498db,
            ),
            3: discord.Embed(
                title="Kapitola III 🎭 Vládce stínů",
                description=(
                    "Muž beze jména, kterému všichni říkají **Vládce stínů**, ovládá sílu zvanou "
                    "**esenciální očištění**. Dokáže člověku vzít schopnosti, identitu i smysl existence.\n\n"
                    "Během jediné noci přišly v **Lumenii** tisíce upírů o svou podstatu. "
                    "Město je plné uprchlíků, kteří ani nevědí, kým vlastně jsou.\n\n"
                    "Po Lumenii přišel na řadu **Aquion**. Nikdo neví, kde Vládce udeří příště."
                ),
                color=0x2c3e50,
            ),
        }
        embed = pages[self.page]
        embed.set_footer(text=f"Act I · {self.page}/3")
        return embed

    async def show_page(self, interaction: discord.Interaction):
        embed = self.get_embed()
        images = {1: URL_RECAP_ALICE, 2: URL_RECAP_REINHARD, 3: URL_RECAP_VLADCE}
        image_embed = discord.Embed()
        image = _attach(image_embed, images[self.page])
        embeds = [image_embed, embed] if image is not None else [embed]
        await _edit_tutorial_panel(interaction, embeds=embeds, view=self, attachments=[image] if image else [])

    @discord.ui.button(label="Zpět", style=discord.ButtonStyle.secondary, emoji="⬅️")
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(1, self.page - 1)
        self._update_buttons()
        await self.show_page(interaction)

    @discord.ui.button(label="Další kapitola", style=discord.ButtonStyle.secondary, emoji="➡️")
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(3, self.page + 1)
        self._update_buttons()
        await self.show_page(interaction)

    @discord.ui.button(label="Přejít k výběru destinace", style=discord.ButtonStyle.success, emoji="✅")
    async def finish_recap(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await _show_destination_choice_followup(interaction)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 4 — Volba destinace
# ══════════════════════════════════════════════════════════════════════════════

def _destination_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🌍  Kde se probudíš?",
        description=(
            "Světlo tě táhne třemi různými směry najednou. Z každého směru cítíš úplně jinou energii. "
            "Každé místo tě čeká, ale ty si můžeš vybrat jen jednu cestu.\n\n"
            "Vyber svoji destinaci:"
        ),
        color=0xFFD700,
    )
    for d in DESTINATIONS.values():
        embed.add_field(name=f"{d['emoji']} {d['name']}", value=d["desc"], inline=False)
    return embed

async def _show_destination_choice(interaction: discord.Interaction):
    await _edit_tutorial_panel(interaction, embed=_destination_embed(), view=DestinationView())

async def _show_destination_choice_followup(interaction: discord.Interaction):
    await _edit_tutorial_panel(interaction, deferred=True, embed=_destination_embed(), view=DestinationView())


class DestinationView(TutorialView):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="Lumenie", style=discord.ButtonStyle.primary, emoji="🏰")
    async def choose_lumenie(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_act2_poster(interaction, dest_key="lumenie")

    @discord.ui.button(label="Aquion", style=discord.ButtonStyle.primary, emoji="🌊")
    async def choose_aquion(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_act2_poster(interaction, dest_key="aquion")

    @discord.ui.button(label="Dračí skála", style=discord.ButtonStyle.primary, emoji="🏔️")
    async def choose_draci_skala(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_act2_poster(interaction, dest_key="draci_skala")


# ══════════════════════════════════════════════════════════════════════════════
# KROK 5 — Random Encounter: První lekce s Arion
# ══════════════════════════════════════════════════════════════════════════════

async def _show_act2_poster(interaction: discord.Interaction, dest_key: str):
    """Beat: plakát Aurionis Act II → první kontakt s Arion."""
    update_profile(interaction.user.id, destination=dest_key)
    embed = discord.Embed(title="Velký omnyoji Hao", color=0x1a1a2e)
    poster = discord.Embed()
    poster_file = _attach(poster, URL_PLAKAT_ACT2)
    await _edit_tutorial_panel(interaction,
        embeds=[poster, embed] if poster_file else [embed],
        view=StoryBeatView(functools.partial(_show_first_contact, dest_key=dest_key)),
        attachments=[poster_file] if poster_file else [],
    )


async def _show_first_contact(interaction: discord.Interaction, dest_key: str):
    """Dialog: první setkání s Arion — volby → reakce → hod na obratnost."""
    embed = discord.Embed(
        title="🐱 Před cechem dobrodruhů",
        description=(
            "> *Pomalu otevřeš oči a všechno se ti zdá zmatené, ale až děsivě známé. "
            "Hlavou ti prochází myšlenka — jestli jsi tu už někdy nebyl. "
            "Modré lampy osvětlují ulici, zatímco ty stojíš před cechem dobrodruhů.*\n\n"
            "Z rohu uličky vyběhne bronzová kočička v magickém klobouku a šťastně zamňouká.\n\n"
            "**„No ne, další! Heeej, ahoooj — nechceš být dobrodruh?“**"
        ),
        color=0x3498db,
    )
    embed.set_footer(text="⭐ Aurionis  ·  Co odpovíš?")
    ask_name = "Kdo jsi?"
    choices = [
        ("Jasně, proč ne?",  "„Tak jo. Někdo jako ty se hodí vždycky. V týhle době jsou dobří silní lidé potřeba.“"),
        ("Ty mluvíš?!",      "*Naježí se.*  „Mluvící člověk!!“ *řekne posměšně.*  „Pche. Vy vyvolení jste všichni stejní.“"),
        (ask_name,           "„Jsem Arion. Vedu guildu bojovníků, dobrodruhů… říkej si tomu, jak chceš.“  *Pousměje se, očividně je na sebe pyšná.*"),
        ("Mlčet",            "„Halooo? Ty jsi ten tichý typ, co?“"),
    ]
    def next_factory(*, already_introduced=False):
        return StoryBeatView(functools.partial(
            _start_encounter, dest_key=dest_key, already_introduced=already_introduced))

    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=DialogChoiceView(choices, next_factory, next_views={
            ask_name: functools.partial(next_factory, already_introduced=True),
        }),
        attachments=[],
    )


@dataclass
class _PendingTutorialRoll:
    source: discord.Interaction
    check: str
    optional: bool
    outcome: Callable
    poster: str
    player_roll: int | None = None
    resolving: bool = False


_pending_tutorial_rolls = {}


async def _start_encounter(interaction: discord.Interaction, dest_key: str, *, already_introduced=False):
    uid = interaction.user.id
    update_profile(uid, destination=dest_key)

    embed = discord.Embed(
        title="🤸 Ukaž, co umíš!",
        description=(
            "Arion zvedne tlapku. Nad ní se zavlní třpytivá koule vody.\n\n"
            "„Než tě vezmu dovnitř, zkusíme, jak rychle uhýbáš. Připrav se. "
            "A jestli máš něco v kapsách, co nesmí zmoknout… no, teď už je trochu pozdě.“\n\n"
            "Koule vyrazí k tobě."
        ),
        color=0x3498db,
    )
    embed.add_field(
        name="🎲 Hod na obratnost",
        value=(
            "Zadej `/roll hod:1d20`. V parametru `check` můžeš vybrat **DEX**.\n"
            "Při výsledku **10 nebo víc** se vyhneš."
        ),
        inline=False,
    )
    await _edit_tutorial_panel(interaction, embed=embed, view=None)
    _wait_for_tutorial_roll(
        interaction, check="DEX", optional=True, poster=URL_PLAKAT_ACT2,
        outcome=functools.partial(_dodge_outcome, dest_key=dest_key, already_introduced=already_introduced),
    )


def _wait_for_tutorial_roll(interaction, *, check, outcome, poster, optional=False):
    identity = _tutorial_character.get() or tutorial_identity(interaction.user.id)
    pending = _PendingTutorialRoll(interaction, check, optional, outcome, poster)
    _pending_tutorial_rolls[identity] = pending

    def expire():
        if _pending_tutorial_rolls.get(identity) is pending:
            del _pending_tutorial_rolls[identity]

    asyncio.get_running_loop().call_later(30 * 60, expire)


async def route_tutorial_roll(interaction, hod: str, attrs: list[str]) -> bool:
    from src.logic.dice import roll_expr

    if not _pending_tutorial_rolls or hod.lower().replace(" ", "") != "1d20":
        return False
    identity = tutorial_identity(interaction.user.id)
    pending = _pending_tutorial_rolls.get(identity)
    if pending is None or pending.source.channel_id != interaction.channel_id:
        return False
    if attrs != [pending.check] and not (pending.optional and not attrs):
        return False
    if pending.resolving:
        await interaction.response.send_message("Tvůj hod se právě vyhodnocuje.", ephemeral=True)
        return True

    pending.resolving = True
    edited_source = False
    try:
        await interaction.response.defer(ephemeral=True)
        if pending.player_roll is None:
            pending.player_roll = roll_expr("1d20").total
        token = _tutorial_character.set(identity)
        try:
            embed, view = pending.outcome(pending.player_roll, pending.player_roll >= 10, identity)
        finally:
            _tutorial_character.reset(token)
        try:
            await _edit_tutorial_panel(pending.source, deferred=True, embed=embed, view=view)
            edited_source = True
        except discord.HTTPException:
            poster = discord.Embed()
            poster_file = _attach(poster, pending.poster)
            try:
                await interaction.edit_original_response(
                    embeds=[poster, embed] if poster_file else [embed], view=view,
                    attachments=[poster_file] if poster_file else [],
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    "Výsledek se nepodařilo zobrazit. Zadej stejný příkaz znovu a zobrazí se původní hod.",
                    ephemeral=True,
                )
                return True
        if _pending_tutorial_rolls.get(identity) is pending:
            del _pending_tutorial_rolls[identity]
    finally:
        pending.resolving = False
    if edited_source:
        await interaction.edit_original_response(
            content=f"Hod **{pending.player_roll}** (hranice **10**). Pokračuj v panelu tutoriálu.")
    return True


def _dodge_outcome(player_roll, success, identity, *, dest_key, already_introduced):
    if success:
        embed = discord.Embed(
            title="💨 Těsně vedle",
            description=(
                f"Hodíš se stranou a koule vody projde těsně kolem tvého ucha, roztříští se o zeď za tebou.\n\n"
                f"Arion na tebe upřeně zírá a pak se rozesměje.\n\n"
                f"**'Máš dobré reflexy! To se mi líbí!'**\n\n"
                f"*Spokojeně se culí a mrskne ocasem.*"
            ),
            color=0x2ecc71,
        )
    else:
        embed = discord.Embed(
            title="💦 Přímo do obličeje",
            description=(
                f"Koule vody ti trefí přímo do obličeje a jsi kompletně promočený.\n\n"
                f"Arion se skoro sesype smíchy.\n\n"
                "**'AHA-HAHA-HAHA! Ach jo, ach jo..'**  *máchne tlapkou*"
            ),
            color=0xe67e22,
        )

    embed.add_field(
        name="🎲 Výsledek zkoušky",
        value=f"Hod **{player_roll}** · hranice **10** · {'úspěch' if success else 'neúspěch'}",
        inline=False,
    )
    embed.set_footer(text="⭐ Aurionis")

    return embed, ArionIntroView(dest_key=dest_key, dodged=success, already_introduced=already_introduced)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 6 — Arion: Představení
# ══════════════════════════════════════════════════════════════════════════════

class ArionIntroView(TutorialView):
    def __init__(self, dest_key: str, dodged: bool = True, *, already_introduced=False):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.dodged   = dodged
        self.already_introduced = already_introduced

    @discord.ui.button(label="Počkat..", style=discord.ButtonStyle.secondary, emoji="👁️")
    async def wait(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.dodged:
            approach = (
                "Ze zdi za tebou ještě stéká voda. Arion k tobě přikráčí "
                "a zvědavě si tě prohlédne od hlavy k patě."
            )
        else:
            approach = (
                "Ještě ti kape voda z vlasů, když k tobě Arion přikráčí. "
                "Nadechne se, jako by chtěla něco říct, ale ještě jednou jí cuknou koutky."
            )
        introduction = (
            "„Tak. A teď ty. Jak se jmenuješ?“" if self.already_introduced else
            "„Já jsem Arion!“ prohlásí pyšně. Líně si olízne tlapku a zvedne k tobě oči.\n\n„A ty jsi?“"
        )

        embed = discord.Embed(
            title="🐱 A ty jsi?",
            description=f"{approach}\n\n{introduction}",
            color=0x3498db,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Arion čeká na odpověď.")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=GuildEntranceView(dest_key=self.dest_key),
        )


class GuildEntranceView(TutorialView):
    def __init__(self, dest_key: str):
        super().__init__(timeout=1800)
        self.dest_key = dest_key

    @discord.ui.button(label="Představit se", style=discord.ButtonStyle.primary, emoji="✍️")
    async def reply_arion(self, interaction: discord.Interaction, button: discord.ui.Button):
        char = get_char(interaction.user.id, get_active_slot(interaction.user.id))
        await interaction.response.send_modal(
            NameRegistrationModal(
                dest_key=self.dest_key,
                existing_name=(char or {}).get("name"),
                source_view=self,
            ),
        )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 7a — Jméno
# ══════════════════════════════════════════════════════════════════════════════

class NameRegistrationModal(TutorialModal, title="Jak se jmenuješ?"):
    char_name = discord.ui.TextInput(
        label="Jméno postavy",
        placeholder="Jak se jmenuje tvá postava?",
        required=True,
        max_length=32,
    )

    def __init__(self, dest_key: str, existing_name: str | None = None, *, source_view):
        super().__init__(source_view=source_view)
        self.dest_key = dest_key
        if existing_name:
            self.char_name.default = existing_name

    async def submit(self, interaction: discord.Interaction):
        new_name = self.char_name.value.strip()
        if not new_name:
            await interaction.response.send_message("Zadej jméno postavy.", ephemeral=True)
            return
        ensure_active(interaction.user.id, new_name)
        _tutorial_character.set(tutorial_identity(interaction.user.id))
        update_profile(interaction.user.id, name=new_name)
        embed = discord.Embed(
            title="🐱  Hm..",
            description=(
                f"*'{new_name}.'*\n\n"
                "Arion to zopakuje nahlas a pomalu jako by zkoušela jak tvé jméno zní ve vzduchu. "
                "Zamračí se a prohlíží si tě velmi důkladně.\n\n"
                "Pak se něco změní.\n\n"
                "Rozběhne se přímo proti tobě."
            ),
            color=0x3498db,
        )
        embed.add_field(
            name="⭐  Perk: Nejobratnější",
            value="-# Arion na tebe skočí dřív než stačíš zareagovat",
            inline=False,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Co teď?")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=ArionLeapView(dest_key=self.dest_key, char_name=new_name),
        )
        try:
            await interaction.user.edit(nick=new_name)
        except discord.Forbidden:
            logger.info("[onboard] Discord přezdívka ponechána (oprávnění nebo hierarchie rolí).")
        except discord.HTTPException:
            logger.exception("[onboard] Discord přezdívku se nepodařilo změnit.")


# ══════════════════════════════════════════════════════════════════════════════
# KROK 7b — Arion prozkoumává / check roll
# ══════════════════════════════════════════════════════════════════════════════

class ArionLeapView(TutorialView):
    def __init__(self, dest_key: str, char_name: str):
        super().__init__(timeout=1800)
        self.dest_key  = dest_key
        self.char_name = char_name

    @discord.ui.button(label="Shodit Arion", style=discord.ButtonStyle.danger, emoji="💪")
    async def throw_arion(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="Vzpomínáš si na něco?",
            description=(
                "Chytíš ji za límec klobouku a prudce zahodíš.\n\n"
                "Arion přistane na čtyřech tlapách pár metrů od tebe, "
                "narovná si klobouk a kouká na tebe s novým respektem.\n\n"
                "*'Oooh... Takže ty jsi tenhle typ.'*\n\n"
                "Chvíli vypadá jako by nad něčím přemýšlela.\n\n"
                "*'Vzpomínáš si na něco?'*"
            ),
            color=0xf0a500,
        )
        embed.set_footer(text="⭐ Aurionis")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=ArionMemoryView(dest_key=self.dest_key),
        )

    @discord.ui.button(label="Nechat jí prohledat", style=discord.ButtonStyle.secondary, emoji="🐾")
    async def let_arion(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="Vzpomínáš si na něco?",
            description=(
                "Necháš ji a Arion začne šplhat po tobě se soustředěným výrazem. "
                "Přičichne ke tvému ramenu, pak ke krku, pak strčí nos přímo do tvých vlasů.\n\n"
                "*'Hm..'*\n\n"
                "Sleze dolů a postaví se před tebe.\n\n"
                "*'Vzpomínáš si na něco?'*"
            ),
            color=0x9b59b6,
        )
        embed.set_footer(text="⭐ Aurionis")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=ArionMemoryView(dest_key=self.dest_key),
        )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 7c — Arion: Paměť?
# ══════════════════════════════════════════════════════════════════════════════

class ArionMemoryView(TutorialView):
    def __init__(self, dest_key: str):
        super().__init__(timeout=1800)
        self.dest_key = dest_key

    async def _go_hm(self, interaction: discord.Interaction, description: str):
        embed = discord.Embed(title="🐱 Arion", description=description, color=0x2c3e50)
        embed.set_footer(text="⭐ Aurionis  ·  Co řekneš?")
        invitation = (
            "Otočí se a zamíří ke dveřím cechu. Klobouk se jí narovná sám od sebe.\n\n"
            "„Pojď dovnitř.“"
        )
        choices = [
            ("Co se děje?", (
                "Arion zvedne hlavu a její výraz se vrátí do normálu — "
                "nebo aspoň do toho, co u ní jako normál působí.\n\n"
                "„…Ale nic, vyvolený. Jen máš zajímavou auru.“\n\n"
                f"{invitation}"
            )),
            ("Mlčet", (
                "Chvíli je ticho. Pak Arion zvedne hlavu.\n\n"
                "„Máš zajímavou auru, vyvolený.“\n\n"
                f"{invitation}"
            )),
        ]
        next_factory = lambda: StoryBeatView(functools.partial(_show_alice_poster, dest_key=self.dest_key))
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=DialogChoiceView(choices, next_factory, reply_title="🐱 Arion"),
        )

    @discord.ui.button(label="Nevzpomínám si.", style=discord.ButtonStyle.secondary, emoji="🤔")
    async def just_no(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go_hm(
            interaction,
            description=(
                "Arion tě chvíli pozoruje a pak tiše sklopí pohled\n\n"
                "*'Hm..'*\n\n"
                "*Trapné ticho přerušuje jen rušná ulice a zvednutý vítr*"
            ),
        )

    @discord.ui.button(label="Kočky přece nemluví…", style=discord.ButtonStyle.secondary, emoji="🐱")
    async def cats_dont_talk(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go_hm(
            interaction,
            description=(
                "Arion na tebe zírá s výrazem absolutní pohrdavé nadřazenosti\n\n"
                "*'Většina lidí taky nemluví..'*\n\n"
                "*Otočí se s pocitem povýšení. Diskuse zřejmě skončila*"
            ),
        )

    @discord.ui.button(label="Mám divný pocit.", style=discord.ButtonStyle.secondary, emoji="💭")
    async def weird_feeling(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go_hm(
            interaction,
            description=(
                "Arion se na tebe podívá trochu jinak než předtím\n\n"
                "*'Hm..'*\n\n"
                "*Nic neřekne. Ale chvíli trvá než odvrátí pohled*"
            ),
        )


class ArionHmView(TutorialView):
    def __init__(self, dest_key: str):
        super().__init__(timeout=1800)
        self.dest_key = dest_key

    @discord.ui.button(label="Hm?", style=discord.ButtonStyle.secondary, emoji="❓")
    async def hm(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🐱  ..Ale nic.",
            description=(
                "Arion zvedne hlavu a její výraz se vrátí do normálu "
                "nebo aspoň do toho, co u ní jako normál působí.\n\n"
                "*'...Ale nic, vyvolený.'*\n\n"
                "Otočí se a zamíří ke dveřím cechu. "
                "Klobouk se na hlavě narovná sám od sebe.\n\n"
                "*'Pojď dovnitř'*"
            ),
            color=0x2c3e50,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Uvnitř je tepleji.")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=EnterGuildInsideView(dest_key=self.dest_key),
        )


async def _show_alice_poster(interaction: discord.Interaction, dest_key: str):
    """Beat: plakát Vládce stínů → vstup do cechu."""
    embed = discord.Embed(title="Vládce stínů", color=0x1a1a2e)
    poster = discord.Embed()
    poster_file = _attach(poster, URL_PLAKAT_ALICE)
    await _edit_tutorial_panel(interaction,
        embeds=[poster, embed] if poster_file else [embed],
        view=EnterGuildInsideView(dest_key=dest_key),
        attachments=[poster_file] if poster_file else [],
    )


async def _show_acceptance(interaction: discord.Interaction, dest_key: str):
    """Beat A: Arion přijme hráče mezi dobrodruhy + dialog → staty."""
    embed = discord.Embed(
        title="📖  Přijetí mezi dobrodruhy",
        description=(
            "Arion přeskočí pult jedním plynulým pohybem a přistane na druhé straně, "
            "kde otevře tlustou, živoucí knihu.\n\n"
            "*„Standardní procedura. Přijmu tě mezi dobrodruhy.“*"
        ),
        color=0x2c3e50,
    )
    poster = discord.Embed()
    poster_file = _attach(poster, URL_ARION_ENCOUNTER)
    embed.set_footer(text="⭐ Aurionis  ·  Co řekneš?")
    choices = [
        ("Co když nechci?",     "„Hloupost! Každý chce být dobrodruh!“"),
        ("Mlčet",              None),
        ("Jak to, že mluvíš?",  "„Jsem magická! Magická kočka!“"),
    ]
    next_factory = lambda: StoryBeatView(functools.partial(_show_stats_intro, dest_key=dest_key))
    await _edit_tutorial_panel(interaction,
        embeds=[poster, embed] if poster_file else [embed],
        view=DialogChoiceView(choices, next_factory),
        attachments=[poster_file] if poster_file else [],
    )


async def _show_stats_intro(interaction: discord.Interaction, dest_key: str):
    """Beat B: destička se rozsvítí → rozdělení statů."""
    embed = discord.Embed(
        title="✨ Rozděl atributy",
        description=(
            "Přejede tlapkou přes zvláštní destičku vedle knihy a ta se rozsvítí "
            "modrou aurou, jako by reagovala na dotyk.\n\n"
            "*„Tak se podíváme, z jakého jsi těsta.“*\n\n"
            "Máš **3 atributové body**. Každým kliknutím přidáš 1 bod do vybraného atributu."
        ),
        color=0x2c3e50,
    )
    embed.set_footer(text="⭐ Aurionis")
    labels     = STAT_LABELS
    base_stats = {s: 0 for s in labels}
    init_stats(interaction.user.id, base_stats=base_stats, ap=3, sp=3)
    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=TutorialSPView(
            dest_key=dest_key,
            portrait_url=None,
            sp_remaining=3,
            stats={s: 0 for s in labels},
        ),
    )


class EnterGuildInsideView(TutorialView):
    def __init__(self, dest_key: str):
        super().__init__(timeout=1800)
        self.dest_key = dest_key

    @discord.ui.button(label="Jít dovnitř", style=discord.ButtonStyle.success, emoji="🚪")
    async def enter(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🏛️  Cech dobrodruhů",
            description=(
                "Dveře se za tebou zavřou a hluk ulice utichne.\n\n"
                "Uvnitř panuje svérázný pořádek — u stolu v rohu se hádají dva trpaslíci "
                "o tom, kdo zabil draka jako poslední. Častokrát slyšíš jméno Aurelion. "
                "Někdo jiný spí na lavici s helmou přes obličej."
            ),
            color=0x2c3e50,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Co řekneš?")
        choices = [
            ("Hezké místo.",           "„Díky! A taky si tu pořádně můžeš namastit kapsu a potkat nové kamarády — super, ne?“"),
            ("Vypadají silně.",        "„Tihleti? Věř mi — pokud chceš být opravdu silný, musíš jít za svoje limity.“"),
            ("Jak jsem se tady vzal?", "„Jo, to nevim… ale nejsi první ani poslední.“"),
        ]
        next_factory = lambda: StoryBeatView(
            functools.partial(_show_acceptance, dest_key=self.dest_key),
            label="Přejít k pultu",
        )
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=DialogChoiceView(choices, next_factory),
        )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 8c — Motivace (View + Modal)
# ══════════════════════════════════════════════════════════════════════════════

class MotivationView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key    = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Odpovědět Arion", style=discord.ButtonStyle.primary, emoji="✍️")
    async def reply_motivation(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            MotivationModal(
                dest_key=self.dest_key,
                portrait_url=self.portrait_url,
                source_view=self,
            ),
        )


class MotivationModal(TutorialModal, title="Tvá motivace"):
    motivation = discord.ui.TextInput(
        label="Proč chceš být dobrodruhem?",
        style=discord.TextStyle.paragraph,
        placeholder="Sláva, bohatství, nebo něco hlubšího?",
        required=True,
        max_length=200,
    )

    def __init__(self, dest_key: str, portrait_url: str | None = None, *, source_view):
        super().__init__(source_view=source_view)
        self.dest_key    = dest_key
        self.portrait_url = portrait_url

    async def submit(self, interaction: discord.Interaction):
        update_profile(interaction.user.id, motivation=self.motivation.value)
        await _show_guild_card(
            interaction,
            dest_key=self.dest_key,
            portrait_url=self.portrait_url,
        )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 8a — Rozdělení atributů (AP)
# ══════════════════════════════════════════════════════════════════════════════

STAT_FULL_NAMES = {
    "STR": "Síla",
    "DEX": "Obratnost",
    "INS": "Instinkty",
    "INT": "Inteligence",
    "CHA": "Charisma",
    "WIS": "Moudrost",
}

class TutorialSPView(TutorialView):
    """Hráč rozděluje 3 AP přímo v tutorialu — každý klik = 1 AP do atributu."""

    def __init__(
        self,
        dest_key: str,
        stats: dict | None,
        portrait_url: str | None,
        sp_remaining: int,
    ):
        super().__init__(timeout=1800)
        self.dest_key     = dest_key
        self.stats        = stats or {}
        self.portrait_url = portrait_url
        self.sp_remaining = sp_remaining
        self._build_buttons()

    def _build_buttons(self):
        self.clear_items()
        labels = STAT_LABELS
        for stat in labels:
            btn = discord.ui.Button(
                label=f"{stat} {self.stats.get(stat, 0)}  ({STAT_FULL_NAMES[stat]})",
                style=discord.ButtonStyle.secondary,
                disabled=(self.sp_remaining <= 0),
            )
            btn.callback = self._make_callback(stat)
            self.add_item(btn)
        if self.sp_remaining <= 0:
            done_btn = discord.ui.Button(
                label="Potvrdit atributy",
                style=discord.ButtonStyle.success,
                emoji="✅",
                row=4,
            )
            done_btn.callback = self._done_callback
            self.add_item(done_btn)

            reset_btn = discord.ui.Button(
                label="Rozdělit znovu",
                style=discord.ButtonStyle.danger,
                emoji="🔄",
                row=4,
            )
            reset_btn.callback = self._reset_callback
            self.add_item(reset_btn)

    def _make_callback(self, stat: str):
        async def callback(interaction: discord.Interaction):
            from src.logic.stats import spend_ap
            success = spend_ap(interaction.user.id, stat, 1)
            if not success:
                await interaction.response.defer()
                return

            self.stats[stat] = self.stats.get(stat, 0) + 1
            self.sp_remaining -= 1
            self._build_buttons()

            stats_lines = "  ·  ".join(
                f"**{s}** {self.stats.get(s, 0)}" for s in STAT_LABELS
            )

            if self.sp_remaining > 0:
                desc = (
                    f"**Zbývá: {self.sp_remaining} AP**\n\n"
                    f"{stats_lines}\n\n"
                    f"Přidáno **+1 {stat}**."
                )
            else:
                desc = (
                    "**Všechny 3 body rozděleny**\n\n"
                    f"{stats_lines}\n\n"
                    "*„Dobrá volba.“*\n\n"
                    "*Světelné koule zhasnou. Sken je kompletní.*"
                )

            embed = discord.Embed(
                title="🎯 Atributové body",
                description=desc,
                color=0x9b59b6,
            )
            embed.set_footer(text="⭐ Aurionis")
            await _edit_tutorial_panel(interaction, embed=embed, view=self)

        return callback

    async def _reset_callback(self, interaction: discord.Interaction):
        labels = STAT_LABELS
        from src.logic.stats import init_stats
        init_stats(interaction.user.id, base_stats={s: 0 for s in labels}, ap=3, sp=3)
        self.stats = {s: 0 for s in labels}
        self.sp_remaining = 3
        self._build_buttons()

        embed = discord.Embed(
            title="🎯 Atributové body",
            description=(
                "**Zbývá: 3 AP**\n\n"
                + " · ".join(f"**{stat}** 0" for stat in labels)
            ),
            color=0x9b59b6,
        )
        embed.set_footer(text="⭐ Aurionis")
        await _edit_tutorial_panel(interaction, embed=embed, view=self)

    async def _done_callback(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🖼️ Portrét postavy",
            description=(
                "Arion nakloní hlavu na stranu.\n\n"
                "*„Můžu si tě nakreslit do záznamu? Miluji umění.“*\n\n"
                "*Kouká na tebe s výrazem, který dává jasně najevo, "
                "že odmítnutí by ji osobně urazilo.*"
            ),
            color=0x9b59b6,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Skoro hotovo.")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=PortraitView(dest_key=self.dest_key),
        )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 8b — Portrét
# ══════════════════════════════════════════════════════════════════════════════

class PortraitView(TutorialView):
    def __init__(self, dest_key: str):
        super().__init__(timeout=1800)
        self.dest_key = dest_key

    @discord.ui.button(label="Přidat portrét", style=discord.ButtonStyle.primary, emoji="🖼️")
    async def upload_portrait(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            PortraitModal(dest_key=self.dest_key, source_view=self),
        )

    @discord.ui.button(label="Přeskočit", style=discord.ButtonStyle.secondary, emoji="🙅")
    async def skip_portrait(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_motivation_prompt(interaction, dest_key=self.dest_key, portrait_url=None)


class PortraitModal(TutorialModal, title="Portrét postavy"):
    url = discord.ui.TextInput(
        label="Odkaz na obrázek (URL)",
        placeholder="Vlož URL obrázku postavy...",
        required=True,
    )

    def __init__(self, dest_key: str, *, source_view):
        super().__init__(source_view=source_view)
        self.dest_key = dest_key

    async def submit(self, interaction: discord.Interaction):
        portrait_url = self.url.value.strip()
        try:
            parsed = urlsplit(portrait_url)
            valid = parsed.scheme in {"http", "https"} and parsed.hostname and len(portrait_url) <= 2048
        except ValueError:
            valid = False
        if not valid:
            await interaction.response.send_message(
                "Vlož platný odkaz na obrázek začínající na https:// nebo http://. "
                "Portrét můžeš také přeskočit.", ephemeral=True)
            return
        update_profile(interaction.user.id, portrait_url=portrait_url)
        await _show_motivation_prompt(interaction, dest_key=self.dest_key, portrait_url=portrait_url)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 8c — Motivace (prompt)
# ══════════════════════════════════════════════════════════════════════════════

async def _show_motivation_prompt(
    interaction: discord.Interaction,
    dest_key: str,
    portrait_url: str | None,
):
    if portrait_url:
        reakce = (
            "Arion vezme tvůj portrét a chvíli ho soustředěně zkoumá. "
            "Pak spokojeně přikývne sama pro sebe.\n\n"
            "„Moc hezké…“\n\n"
        )
    else:
        reakce = (
            "Arion mávne tlapkou, že to nevadí.\n\n"
            "„Jak chceš — tak třeba příště.“\n\n"
        )
    embed = discord.Embed(
        title="📜 Motivace postavy",
        description=(
            f"{reakce}"
            "Arion otočí průkaz k tobě. Vespod zbývá jedno prázdné pole. "
            "Pero se nad ním samo zdvihne a čeká.\n\n"
            "„Proč vlastně chceš být dobrodruhem?“\n\n"
            "*Odpověď bude vidět v průkazu postavy.*"
        ),
        color=0x9b59b6,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis  ·  Arion poslouchá.")
    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=MotivationView(dest_key=dest_key, portrait_url=portrait_url),
    )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 8d — Průkaz dobrodruha
# ══════════════════════════════════════════════════════════════════════════════

async def _show_guild_card(
    interaction: discord.Interaction,
    dest_key: str,
    portrait_url: str | None,
):
    # Přidej rank roli
    role = interaction.guild.get_role(ROLE_DOBRODRUH_F3_ID)
    if role:
        try:
            await interaction.user.add_roles(role)
        except Exception:
            logger.exception('[onboard] potlačená chyba')

    embed = discord.Embed(
        title="💰 Vstupní poplatek",
        description=(
            "Arion sáhne pod pult a vytáhne starý kožený váček s cechovní pečetí.\n\n"
            "*„Mňau… Vstupní poplatek je sto zlatých…“*\n\n"
            "Arion si hluboce povzdychne, ale následně výraz změní v euforii.\n\n"
            "*„…ale jsou temné časy a každý dobrodruh se počítá, "
            "takže tentokrát platíme my vám!“*"
        ),
        color=0xFFD700,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis  ·  Co řekneš?")

    choices = [
        ("Neskončíte takhle švorc?",
         "„Pravděpodobně! Ale jak říkám — hodí se nám teď každý schopný dobrodruh!“"),
        ("Díky.", "„Není zač.“"),
        ("Mlčet", None),
    ]
    next_factory = lambda: StoryBeatView(
        functools.partial(_show_card_handover, dest_key=dest_key,
                          portrait_url=portrait_url)
    )
    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=DialogChoiceView(choices, next_factory),
    )


async def _show_card_handover(
    interaction: discord.Interaction,
    dest_key: str,
    portrait_url: str | None,
):
    embed = discord.Embed(
        title="📜 Průkaz dobrodruha",
        description=(
            "Arion ti přes pult podá průkaz dobrodruha a kožený váček.\n\n"
            "„Tak. Teď už jsi jeden z nás.“"
        ),
        color=0xFFD700,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis")
    await _edit_tutorial_panel(
        interaction, embed=embed, view=GoldView(dest_key=dest_key, portrait_url=portrait_url),
    )


# ══════════════════════════════════════════════════════════════════════════════
# KROK 9 — Zlaté a rozloučení s Arion
# ══════════════════════════════════════════════════════════════════════════════

class GoldView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key     = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Převzít váček", style=discord.ButtonStyle.success, emoji="💰")
    async def receive_gold(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Ochrana před double-klikem — deaktivuj tlačítko okamžitě
        button.disabled = True
        await interaction.response.defer()

        uid = pkey(interaction.user.id)
        profile_doc, gold_doc, silver_doc = map(os.path.basename, (DATA_FILE, ECONOMY_FILE, SILVER))

        def grant(docs):
            profile = docs[profile_doc].setdefault(uid, {})
            if profile.get("gold_received"):
                return False
            gold, silver = docs[gold_doc], docs[silver_doc]
            owner_key = str(interaction.user.id)
            gold[uid] = gold.get(uid, 0) + 100
            silver[owner_key] = silver.get(owner_key, 0) + 100
            profile["gold_received"] = True
            return True

        received = db.update_documents([profile_doc, gold_doc, silver_doc], grant)
        reward_text = (f"**+100** {COIN}  ·  **+100** {COIN_SILVER} připsáno na tvé konto"
                       if received else "Cechovní odměnu už máš u sebe.")

        dest = DESTINATIONS[self.dest_key]
        embed = discord.Embed(
            title="🪙 Cechovní odměna",
            description=(
                "Zlaté uvnitř cinkají velmi přesvědčivě.\n\n"
                f"{reward_text}\n\n"
                "Arion ještě prohodí:\n\n"
                "„Svět tam venku není moc přívětivý… "
                "obzvlášť teď, za Turnaje. Dávej na sebe pozor.“\n\n"
                f"„{dest['emoji']} {dest['name']} tě čeká.“\n\n"
                "„Je čas se vyzbrojit. Pojď za mnou.“\n\n"
                "Arion tě zavede do cechovního skladu. Podél stěn stojí stojany se zbraněmi. "
                "Tlapkou ukáže na několik z nich.\n\n"
                "„Tak. Co ti padne do ruky?“\n\n"
                "*Vyber si sadu. Její obsah uvidíš před potvrzením.*"
            ),
            color=0xFFD700,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text="⭐ Aurionis")

        await _edit_tutorial_panel(interaction, deferred=True,
            embed=embed,
            view=LoadoutSelectView(dest_key=self.dest_key, portrait_url=self.portrait_url),
        )




# ══════════════════════════════════════════════════════════════════════════════
# NOVÝ FLOW: LOADOUT → PERKY
# ══════════════════════════════════════════════════════════════════════════════

class LoadoutSelectView(TutorialView):
    """Hráč si vybere loadout (vybavení + prvotní perk)."""
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        self._build_buttons()

    def _build_buttons(self):
        self.clear_items()
        for loadout_id, loadout in LOADOUTS.items():
            btn = discord.ui.Button(
                label=f"{loadout['emoji']} {loadout['name']}",
                style=discord.ButtonStyle.secondary,
                custom_id=f"loadout:{loadout_id}",
            )
            btn.callback = self._make_callback(loadout_id)
            self.add_item(btn)

    def _make_callback(self, loadout_id: str):
        async def callback(interaction: discord.Interaction):
            await _show_loadout_confirm(
                interaction,
                dest_key=self.dest_key,
                portrait_url=self.portrait_url,
                loadout_id=loadout_id,
            )
        return callback


async def _show_loadout_confirm(interaction, dest_key, portrait_url, loadout_id):
    """Ukáže tabulku vybavení + perku a tlačítka Potvrdit / Vybrat znovu."""
    loadout = LOADOUTS.get(loadout_id)
    if not loadout:
        await interaction.response.defer()
        return
    items_db = _loadout_items_db()
    radky = []
    for item_id, qty in loadout.get("items", []):
        nazev = items_db.get(item_id, {}).get("name", item_id)
        radky.append(f"• {nazev}" + (f"  **×{qty}**" if qty > 1 else ""))
    embed = discord.Embed(
        title=f"{loadout['emoji']}  {loadout['name']}",
        description=(
            f"*{loadout['desc']}*\n\n"
            "**Obsah sady**\n" + "\n".join(radky) +
            f"\n\n**Perk v sadě:** `{_perk_name(loadout['perk'])}`"
        ),
        color=0xFFD700,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=LoadoutConfirmView(dest_key, portrait_url, loadout_id),
    )


class LoadoutConfirmView(TutorialView):
    """Potvrzení loadoutu před výběrem perků."""
    def __init__(self, dest_key, portrait_url, loadout_id):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        self.loadout_id = loadout_id

    @discord.ui.button(label="Vzít tuto sadu", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_perk_selection(
            interaction,
            dest_key=self.dest_key,
            portrait_url=self.portrait_url,
            loadout_id=self.loadout_id,
        )

    @discord.ui.button(label="Zpět k výběru", style=discord.ButtonStyle.secondary, emoji="↩️")
    async def reselect(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🎒  Výběr vybavení",
            description="*Vyber si startovní vybavení a prvotní perk.*",
            color=0xFFD700,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text="⭐ Aurionis  ·  Vyber si vybavení.")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=LoadoutSelectView(dest_key=self.dest_key, portrait_url=self.portrait_url),
        )


async def _show_perk_selection(
    interaction: discord.Interaction,
    dest_key: str,
    portrait_url: str | None,
    loadout_id: str,
):
    """Zobraz výběr 4 perků."""
    loadout = LOADOUTS.get(loadout_id)
    if not loadout:
        await interaction.response.defer()
        return

    view = PerkSelectionView(
        dest_key=dest_key,
        portrait_url=portrait_url,
        loadout_id=loadout_id,
        selected_perks=[],
        max_perks=4,
    )
    await _edit_tutorial_panel(interaction, embed=view.get_embed(), view=view)


class PerkSelectionView(TutorialView):
    """Hráč si vybere 4 perky."""
    def __init__(self, dest_key: str, portrait_url: str | None, loadout_id: str,
                 selected_perks: list[str], max_perks: int):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        self.loadout_id = loadout_id
        self.selected_perks = selected_perks
        self.max_perks = max_perks
        self._load_perk_catalog()
        self._build_perk_picker()
        self._add_finish_button()

    def _load_perk_catalog(self):
        try:
            from src.core.dnd.perks import load_perks
            self.perks = load_perks()
        except Exception:
            logger.exception("[onboard] Chyba při načtení perků")
            self.perks = {}

    def get_embed(self) -> discord.Embed:
        loadout = LOADOUTS[self.loadout_id]
        perk_name = self.perks.get(loadout["perk"], {}).get("name", loadout["perk"])
        description = (
            f"Sada **{loadout['name']}** obsahuje perk **{perk_name}**. "
            f"Vyber si k němu **{self.max_perks} další startovní perky**.\n\n"
            f"**Vybráno {len(self.selected_perks)} ze {self.max_perks}**"
        )
        if self.selected_perks:
            description += "\n\n" + "\n".join(
                f"• {self.perks.get(perk_id, {}).get('name', perk_id)}" for perk_id in self.selected_perks
            )
        embed = discord.Embed(title="🎯 Startovní perky", description=description, color=0x9b59b6)
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text="⭐ Aurionis")
        return embed

    def _available_perks(self) -> list[tuple[str, dict]]:
        perk_list = []
        blocked = set(self.selected_perks)
        loadout = LOADOUTS.get(self.loadout_id, {})
        if loadout.get("perk"):
            blocked.add(loadout["perk"])

        for perk_id, perk in self.perks.items():
            if perk_id in blocked:
                continue
            # Startovní pool = jen ZÁKLADNÍ dovednosti (smlouvání, plížení, vaření…).
            # Magie ani výzbrojové skilly sem nepatří — ty si hráč bere přes loadout.
            if perk.get("group") != "Základní":
                continue
            is_tier_one = perk_id.endswith("_1") or perk_id == "magicke_citeni"
            if is_tier_one:
                perk_list.append((perk_id, perk))

        return perk_list

    def _build_perk_picker(self):
        remaining = self.max_perks - len(self.selected_perks)
        if remaining <= 0:
            return

        perk_list = self._available_perks()
        if not perk_list:
            btn = discord.ui.Button(
                label="Perky se nepodařilo načíst",
                style=discord.ButtonStyle.danger,
                disabled=True,
            )
            self.add_item(btn)
            return

        options = [
            discord.SelectOption(
                label=perk.get("name", perk_id)[:100],
                value=perk_id,
                description=" ".join((perk.get("desc") or "").split())[:100] or None,
            )
            for perk_id, perk in perk_list[:25]
        ]
        picker = discord.ui.Select(
            placeholder=f"Vyber zbývající perky ({remaining})",
            min_values=1,
            max_values=min(remaining, len(options)),
            options=options,
            row=0,
        )
        picker.callback = self._select_perks
        self.add_item(picker)

    async def _select_perks(self, interaction: discord.Interaction):
        remaining = self.max_perks - len(self.selected_perks)
        for perk_id in interaction.data.get("values", [])[:remaining]:
            if perk_id not in self.selected_perks:
                self.selected_perks.append(perk_id)

        self.clear_items()
        self._build_perk_picker()
        self._add_finish_button()

        await _edit_tutorial_panel(interaction, embed=self.get_embed(), view=self)

    def _add_finish_button(self):
        if len(self.selected_perks) >= self.max_perks:
            confirm_btn = discord.ui.Button(
                label="Potvrdit perky",
                style=discord.ButtonStyle.success,
                emoji="✅",
                row=4,
            )
            confirm_btn.callback = self._finish
            self.add_item(confirm_btn)

            reset_btn = discord.ui.Button(
                label="Vybrat všechny znovu",
                style=discord.ButtonStyle.danger,
                emoji="🔄",
                row=4,
            )
            reset_btn.callback = self._reset_perks
            self.add_item(reset_btn)

    async def _finish(self, interaction: discord.Interaction):
        # Hráč je hotov, přidělíme mu perky a itemy.
        await _finalize_tutorial(
            interaction,
            dest_key=self.dest_key,
            portrait_url=self.portrait_url,
            loadout_id=self.loadout_id,
            additional_perks=self.selected_perks,
        )

    async def _reset_perks(self, interaction: discord.Interaction):
        """Reset perk selection."""
        self.selected_perks = []
        self._load_perk_catalog()
        self.clear_items()
        self._build_perk_picker()
        self._add_finish_button()

        await _edit_tutorial_panel(interaction, embed=self.get_embed(), view=self)


async def _show_arion_farewell(interaction, dest_key, portrait_url):
    """Beat: rozloučení s Arion → plakát Poslední Aurelion → nástěnka."""
    embed = discord.Embed(
        title="🐱  Arion",
        description=(
            "Arion tě zavede zpátky k pultu. Zaklapne knihu a vyskočí si na desku.\n\n"
            "„Tak se měj. A mrkni na nástěnku, než ti všechny dobrý zakázky rozeberou.“"
        ),
        color=0xb87333,
    )
    embed.set_footer(text="⭐ Aurionis  ·  Co řekneš?")
    choices = [
        ("Díky, Arion.",    "*Kočka na tebe spokojeně zavrní.*"),
        ("Měj se, kočko.",  "*Arion od tebe naštvaně odvrátí pohled.*"),
        ("Mlčet",          "*Arion ti packou zamává a zazubí se.*"),
    ]
    next_factory = lambda: StoryBeatView(
        functools.partial(_show_aurelion_poster, dest_key=dest_key, portrait_url=portrait_url),
        label="Zamířit k nástěnce",
    )
    await _edit_tutorial_panel(interaction,
        embed=embed, view=DialogChoiceView(choices, next_factory),
    )


async def _show_aurelion_poster(interaction, dest_key, portrait_url):
    """Beat: plakát Poslední Aurelion → nástěnka."""
    embed = discord.Embed(title="Poslední Aurelion", color=0xe74c3c)
    poster = discord.Embed()
    poster_file = _attach(poster, URL_PLAKAT_AURELION)
    embed.set_footer(text="⭐ Aurionis  ·  Podívej se na nástěnku.")
    await _edit_tutorial_panel(interaction,
        embeds=[poster, embed] if poster_file else [embed],
        view=StoryBeatView(
            functools.partial(_show_ready, dest_key=dest_key, portrait_url=portrait_url)
        ),
        attachments=[poster_file] if poster_file else [],
    )


async def _show_ready(interaction, dest_key, portrait_url):
    """Beat: 'Připraven/a!' tipy → nástěnka."""
    embed = discord.Embed(
        title="🎒 Výbava připravena",
        description=(
            "Výbavu i perky už máš u sebe.\n\n"
            "- `/inv` — prohlédnout výbavu\n"
            "- `/equip` — nasadit předmět\n"
            "- `/perks show` — zobrazit perky\n"
            "- `/staty` — rozdělit body\n"
            "- `/profile` — otevřít průkaz postavy\n\n"
            "Než odejdeš z cechu, můžeš se podívat na nástěnku."
        ),
        color=0x27ae60,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis")
    await _edit_tutorial_panel(interaction,
        embed=embed,
        view=BulletinBoardView(dest_key=dest_key, portrait_url=portrait_url),
    )


async def _finalize_tutorial(
    interaction: discord.Interaction,
    dest_key: str,
    portrait_url: str | None,
    loadout_id: str,
    additional_perks: list[str],
):
    """Přidělí hráči itemy, perky a pokračuje do závěru tutorialu."""
    from src.core.dnd.perks import load_perks

    user_id = pkey(interaction.user.id)
    loadout = LOADOUTS.get(loadout_id)
    if not loadout:
        await interaction.response.send_message("Tahle sada už není dostupná.", ephemeral=True)
        return
    try:
        perks = load_perks()
        eligible = {
            perk_id for perk_id, perk in perks.items()
            if perk.get("group") == "Základní"
            and (perk_id.endswith("_1") or perk_id == "magicke_citeni")
            and perk_id != loadout["perk"]
        }
        if len(set(additional_perks)) != 4 or not set(additional_perks) <= eligible:
            await interaction.response.send_message(
                "Výběr perků se změnil. Klikni na Vybrat všechny znovu.", ephemeral=True)
            return

        profile_doc, perks_doc = map(os.path.basename, (DATA_FILE, PLAYER_PERKS))

        def grant(docs):
            profile = docs[profile_doc].setdefault(user_id, {"rank": "F3"})
            if profile.get("loadout_selected"):
                return
            player = docs[perks_doc].setdefault(user_id, {"perks": [], "cooldowns": {}, "progress": {}})
            player["perks"] = list(dict.fromkeys([*player.get("perks", []), loadout["perk"], *additional_perks]))
            for item_id, qty in loadout["items"]:
                add_registered_item_to_profile(profile, item_id, qty)
            profile.update(loadout_selected=loadout_id, perks_selected=len(additional_perks))

        db.update_documents([profile_doc, perks_doc], grant)
    except Exception:
        logger.exception("[onboard] startovní výbavu se nepodařilo uložit")
        await interaction.response.send_message(
            "Startovní výbavu se nepodařilo uložit. Zkus znovu Potvrdit perky.", ephemeral=True)
        return

    await _show_arion_farewell(interaction, dest_key, portrait_url)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 10 — Nástěnka, vize, charisma hod
# ══════════════════════════════════════════════════════════════════════════════

class BulletinBoardView(TutorialView):
    """Hráč si všimne nástěnky a turnajového seznamu."""
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key     = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Podívat se na nástěnku", style=discord.ButtonStyle.secondary, emoji="📋")
    async def look_bulletin(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="📋  Nástěnka cechu",
            description=(
                "Zastavíš se u vývěsky u dveří.\n\n"
                "Visí tu různé zakázky.. vybírání odměn, eskorty, průzkum "
                "a každý má vedle sebe cechovní pečeť s označením minimálního ranku. "
                "**Žádný není pro F3...**\n\n"
                "Pod úkoly visí ručně psaný list. Jiný papír, jiný rukopis. "
                "V záhlaví stojí **Turnaj Hvězdy**."
            ),
            color=0x2c3e50,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text="⭐ Aurionis")

        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=TournamentNoticeView(dest_key=self.dest_key, portrait_url=self.portrait_url),
        )


class TournamentNoticeView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Přečíst turnajový list", style=discord.ButtonStyle.secondary, emoji="✨")
    async def read_notice(self, interaction: discord.Interaction, button: discord.ui.Button):
        from src.core.dnd.aurionis import build_tournament_embed

        tournament = build_tournament_embed()
        embed = discord.Embed(
            title="✨ Turnajový list",
            description="Přistoupíš blíž a pročteš si seznam postupujících do druhého kola.",
            color=0x2c3e50,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        await _edit_tutorial_panel(
            interaction, embed=embed,
            view=VisionView(dest_key=self.dest_key, portrait_url=self.portrait_url),
        )
        await interaction.followup.send(
            "Aktuální seznam kdykoli otevřeš přes `/tournament list`.",
            embed=tournament, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


class VisionView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Zamyslet se", style=discord.ButtonStyle.secondary, emoji="💭")
    async def think(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="💭 Útržek vzpomínky",
            description=(
                "Ještě hledíš na turnajový list, když se ti před očima na vteřinu rozmaže písmo.\n\n"
                "*Ležíš na zemi a na rukou máš krev, scéna je rozmazaná.*\n"
                "*Od tebe pomalu odchází muž v masce… vypadá jako šašek?*\n\n"
                "**„Dávej pozor…“**\n\n"
                "Jsi zpátky v cechu. Tvoje duše se chvěje.\n\n"
                "**VZPOMEŇ SI!!!!**\n\n"
                "Zadej `/roll hod:1d20 check:WIS`. Při výsledku **10 nebo víc** se ti vzpomínka vrátí."
            ),
            color=0x1a1a2e,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        await _edit_tutorial_panel(interaction, embed=embed, view=None)
        _wait_for_tutorial_roll(
            interaction, check="WIS", poster=URL_PLAKAT_AURELION,
            outcome=functools.partial(_memory_outcome, dest_key=self.dest_key, portrait_url=self.portrait_url),
        )


_TUTORIAL_MEMORY = (
    "Muž v masce šaška. Ostrov, voda a písek. Krev na rukou. "
    "\"Dávej pozor.\" — Jméno ani místo si nevybavím, ale vím, že to nebylo poprvé."
)


def _memory_outcome(player_roll, success, identity, *, dest_key, portrait_url):
    arion_line = (
        "*Arion zvedne oči od knihy a chvíli tě ostražitě sleduje bez pohnutí.*\n"
        "„Paměť se ti vrací. Pomalu… ale vrací.“"
    )
    outcome_desc = (
        "Soustředíš se a zhluboka se nadechneš.\n\n"
        "Na vteřinu se obraz zostří.\n\n"
        "*Muž v masce… Šašek… stojí blíž než v první vizi. Vidíš ho zřetelněji.*\n\n"
        "*Maska nedává najevo žádné emoce. Ani úsměv, ani hněv. Jen prázdnota.*\n\n"
        "*Za ním…? Nebo pod ním? Voda. Všude voda a písek.*\n"
        "*Ostrov. Malý a izolovaný. Cítíš sůl a vítr…*\n\n"
        "*A pak ten hlas, klidný jako rozsudek:*\n\n"
        "**„Dávej pozor.“**\n\n"
        "*Jméno se ti nevybaví. Ani místo.*\n"
        "*Ale víš, že to není poprvé, co jsi ho viděl/a.*\n\n"
        f"{arion_line}"
    )


    if success:
        uid, slot, _ = identity

        def remember(profiles):
            memories = profiles.setdefault(f"{uid}:{slot}", {}).setdefault("memories", [])
            if _TUTORIAL_MEMORY not in memories:
                memories.append(_TUTORIAL_MEMORY)

        update_json(DATA_FILE, remember)
        title = "🌟 Vzpomínka se vrací"
        description = outcome_desc + "\n\n*Vzpomínku najdeš v `/memory show`.*"
        color = 0x27ae60
    else:
        title = "💭 Vzpomínka mizí"
        description = (
            "Zkusíš se zachytit posledního útržku. Než se obraz stačí zaostřit, zmizí.\n\n"
            "Hluk cechu se pomalu vrací."
        )
        color = 0x1a1a2e
    embed = discord.Embed(title=title, description=description, color=color)
    embed.add_field(
        name="🎲 Hod na moudrost",
        value=f"Hod **{player_roll}** · hranice **10** · {'úspěch' if success else 'neúspěch'}",
        inline=False,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    return embed, _GuildHubEntryView(dest_key=dest_key, portrait_url=portrait_url)


# ══════════════════════════════════════════════════════════════════════════════
# KROK 10b — Síň cechu: NPC hub (promluv si s lidmi, nebo odejdi)
# ══════════════════════════════════════════════════════════════════════════════

# Registr NPC v síni — přidat dalšího = přidat položku + handler do _NPC_HANDLERS
GUILD_NPCS = [
    {"id": "runar",     "label": "Promluvit s runovým mágem", "emoji": "🔮"},
    {"id": "trpaslici", "label": "Přisednout k trpaslíkům",    "emoji": "🍺"},
    {"id": "rohac",     "label": "Přisednout k muži s rohy",   "emoji": "😈"},
]


async def _show_guild_hub(interaction: discord.Interaction, dest_key: str, portrait_url: str | None = None):
    """Rozcestník v síni cechu — NPC tlačítka + odchod."""
    embed = discord.Embed(
        title="🏛️  Síň cechu",
        description=(
            "Vzpamatuješ se. Jsi pořád v síni cechu — *Hluk síně tě vrátí do přítomnosti.*\n\n"
            "Kolem postává pár dobrodruhů. Někteří si tě měří pohledem, jiní se baví mezi sebou. "
            "Trpaslíci se v rohu pořád dohadují o drakovi. Poblíž sedí runový mág a u dalšího stolu "
            "zahlédneš muže s rohy. Než vyrazíš do světa, můžeš si s někým promluvit.\n\n"
            "*Nebo prostě odejdi.*"
        ),
        color=0x8e44ad,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis  ·  Promluv si, nebo odejdi.")
    await _edit_tutorial_art(
        interaction, embed=embed, image_name=URL_PLAKAT_AURELION,
        view=GuildHubView(dest_key, portrait_url),
    )


class _GuildNPCButton(discord.ui.Button):
    def __init__(self, npc: dict, dest_key: str, portrait_url: str | None):
        super().__init__(label=npc["label"], style=discord.ButtonStyle.secondary,
                         emoji=npc.get("emoji"), row=0)
        self.npc = npc
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    async def callback(self, interaction: discord.Interaction):
        handler = _NPC_HANDLERS.get(self.npc["id"])
        if handler is None:
            await interaction.response.defer()
            return
        await handler(interaction, self.dest_key, self.portrait_url)


class GuildHubView(TutorialView):
    """Hub v síni cechu — dynamická NPC tlačítka + odchod."""
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        for npc in GUILD_NPCS:
            self.add_item(_GuildNPCButton(npc, dest_key, portrait_url))

    @discord.ui.button(label="Odejít z cechu", style=discord.ButtonStyle.primary, emoji="🚪", row=1)
    async def leave_hub(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🚪 U dveří cechu",
            description="Naposledy se rozhlédneš po síni a vykročíš ke dveřím.",
            color=0x2c3e50,
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text="⭐ Aurionis")
        uid = interaction.user.id
        slot = get_active_slot(uid)
        character_id = (get_char(uid, slot) or {}).get("id")
        await _edit_tutorial_panel(interaction,
            embed=embed,
            view=FinalEnterView(dest_key=self.dest_key, portrait_url=self.portrait_url,
                                slot=slot, character_id=character_id),
            attachments=[],
        )


class _GuildHubEntryView(TutorialView):
    """Přechod z vize zpět do reality → síň cechu (hub)."""
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Rozhlédnout se po síni", style=discord.ButtonStyle.secondary, emoji="👁️")
    async def snap_back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_guild_hub(interaction, self.dest_key, self.portrait_url)


class _BackToHubView(TutorialView):
    """Návrat do síně cechu po rozhovoru s NPC."""
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Zpět do síně", style=discord.ButtonStyle.primary, emoji="↩️")
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _show_guild_hub(interaction, self.dest_key, self.portrait_url)


# ── NPC: Runový mág ───────────────────────────────────────────────────────────
async def _show_npc_runar(interaction: discord.Interaction, dest_key: str, portrait_url: str | None = None):
    if _npc_first_visit(interaction.user.id, "runar"):
        desc = (
            "*Podsaditý muž v bohatě zdobeném rouchu se opírá o sloup. "
            "V dlani mu líně víří chuchvalec fialové runové energie. "
            "Když si tě všimne, zazubí se od ucha k uchu.*\n\n"
            "**„Hej ty! Co koukáš jak péro z ptáka…“**\n\n"
            "**„Vypadáš zmateně. Ty vůbec nevypadáš jako někdo, kdo ví, jak funguje magie… "
            "Já jo. Hehe.“**\n\n"
            "**„Ale neboj, já nejsem žádnej chamtivec… Chceš to slyšet?“**"
        )
    else:
        desc = (
            "*Mág tě zmerčí a protáhne obličej.*\n\n"
            "**„Á, ty zvědavče. Zase runy? No dobrá — ptej se…“**"
        )
    embed = discord.Embed(title="🔮  Runový mág", description=desc, color=0x8e44ad)
    embed.set_footer(text="⭐ Aurionis  ·  Co uděláš?")
    await _edit_tutorial_art(
        interaction, embed=embed, image_name="npc_runar.png",
        view=NpcRunarView(dest_key, portrait_url),
    )


class NpcRunarView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Chci to slyšet", style=discord.ButtonStyle.success, emoji="👂")
    async def listen(self, interaction: discord.Interaction, button: discord.ui.Button):
        view  = RunarMonologueView(self.dest_key, self.portrait_url, page=0)
        embed = view._embed()
        await _edit_tutorial_panel(interaction, embed=embed, view=view)

    @discord.ui.button(label="Ignorovat", style=discord.ButtonStyle.secondary, emoji="🙄")
    async def ignore(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🔮  Runový mág",
            description="**„Ok.“**\n\n*Pokrčí rameny a znovu se opře o sloup.*",
            color=0x8e44ad,
        )
        await _edit_tutorial_panel(interaction,
            embed=embed, view=_BackToHubView(self.dest_key, self.portrait_url), attachments=[])


# ── Runový mág: monolog o runách (stránkovaný, ukecanej) ──────────────────────
_RUNAR_MONO = [
    {"kind": "next", "text":
        "**„Jak používat magii je tvá otázka?“**\n\n"
        "„Na to mám jednoduchou odpověď…“\n\n"
        "**„Runy!“**"},
    {"kind": "interject", "opts": ["…runové kameny?", "(mlčet)"], "text":
        "„Runy jsou ve světě magie všude kolem nás…“\n\n"
        "„Svitek? Runy. Zbraně se speciálním efektem? Runy. To magické tetování, "
        "co dává nějakému šílenci nadlidské schopnosti? Runy.“\n\n"
        "„Šutry, co mají na sobě runy? Eh… co by to tak asi mohlo být…“"},
    {"kind": "next", "text":
        "*Než stačíš pořádně otevřít pusu, přeruší tě.*\n\n"
        "**„—Ano ano! Runové kameny!“**\n\n"
        "„Ehm ehm… Runy ovšem nemůže kdokoliv dát kamkoliv a pak to jakkoliv "
        "využívat. Mají svoje pravidla…“"},
    {"kind": "next", "text":
        "„Určité věci použití run na nich vyrytých nesnesou dobře. Například svitky — "
        "pokud je nedáš do grimoáru, většinou se ti po jednom použití rozpadnou v ruce.“\n\n"
        "„A když se runy vyryjí na člověka? Ty můžou způsobit až smrt — při větším "
        "množství, někdy i při malém…“"},
    {"kind": "next", "text":
        "„Proto runy nejčastěji používáme na hůlkách, speciálních kamenech a na "
        "ostatních věcech, co jejich sílu snesou.“"},
    {"kind": "interject", "opts": ["Takže když…", "(mlčet)"], "text":
        "„Taky bych mohl dodat, že runy rozdělujeme na **pasivní** a **aktivní**.“\n\n"
        "„Aktivní jsou většinou třeba kouzla v hůlkách — a většinou žerou manu. "
        "Pasivní bývají na zbroji — mečích, brnění, lukách…“\n\n"
        "„Toto ovšem není pravidlem…“"},
    {"kind": "end", "text":
        "*Nenechá tě dokončit.*\n\n"
        "**„—Pšt! Ještě jsem neskončil.“**\n\n"
        "„Runy jsou komplikovaná věc. Neměl by sis se žádnýma silnýma runama "
        "zahrávat, pokud nejsi pod dozorem experta…“"},
]


class RunarMonologueView(TutorialView):
    """Ukecanej monolog runového mága — stránkování + interjekce (přeruší tě)."""
    def __init__(self, dest_key: str, portrait_url: str | None = None, page: int = 0):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        self.page = page
        self._build()

    def _build(self):
        self.clear_items()
        p = _RUNAR_MONO[self.page]
        if p["kind"] == "next":
            b = discord.ui.Button(label="Poslouchat dál", style=discord.ButtonStyle.secondary, emoji="➡️")
            b.callback = self._advance
            self.add_item(b)
        elif p["kind"] == "interject":
            for opt in p["opts"]:
                b = discord.ui.Button(label=opt, style=discord.ButtonStyle.secondary)
                b.callback = self._advance
                self.add_item(b)
        else:  # end
            b = discord.ui.Button(label="Zpět do síně", style=discord.ButtonStyle.success, emoji="✅")
            b.callback = self._end
            self.add_item(b)

    def _embed(self):
        return discord.Embed(title="🔮  Runový mág",
                             description=_RUNAR_MONO[self.page]["text"], color=0x8e44ad)

    async def _advance(self, interaction: discord.Interaction):
        self.page += 1
        self._build()
        embed = self._embed()
        await _edit_tutorial_panel(interaction, embed=embed, view=self)

    async def _end(self, interaction: discord.Interaction):
        await _show_guild_hub(interaction, self.dest_key, self.portrait_url)


# ── NPC: Trpaslíci z Kazad'horu (větvený dialog + CHA check o láhev) ───────────
def _npc_first_visit(user_id: int, npc_id: str) -> bool:
    """True při prvním rozhovoru s NPC (a poznamená si to). False = už s ním mluvil."""
    data = load_json(DATA_FILE, default={})
    prof = data.setdefault(pkey(user_id), {})
    seen = prof.setdefault("tutorial_npc_seen", [])
    if npc_id in seen:
        return False
    seen.append(npc_id)
    save_json(DATA_FILE, data)
    return True


class NodeDialogueView(TutorialView):
    """Sdílený základ uzlových NPC dialogů (větvení + speciální akce).
    Podtřída dodá: TITLE, COLOR, IMAGE, NODES a metody _kind_<x> / _target_<x>."""
    TITLE = ""
    COLOR = 0x000000
    IMAGE = None
    NODES: dict = {}

    def __init__(self, dest_key: str, portrait_url: str | None = None, node: str = "intro"):
        super().__init__(timeout=1800)
        self.dest_key = dest_key
        self.portrait_url = portrait_url
        self.node = node
        self._build()

    def _build(self):
        self.clear_items()
        n = self.NODES[self.node]
        kind = n.get("kind")
        if kind:
            b = discord.ui.Button(label=n.get("button", "Pokračovat"),
                                  style=n.get("button_style", discord.ButtonStyle.primary))
            b.callback = self._make_kind(kind)
            self.add_item(b)
            return
        for label, target in n["opts"]:
            b = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            b.callback = self._make_nav(target)
            self.add_item(b)

    def _embed(self, text: str | None = None):
        return discord.Embed(
            title=self.TITLE,
            description=text if text is not None else self.NODES[self.node]["text"],
            color=self.COLOR,
        )

    async def _edit(self, interaction: discord.Interaction, text: str | None = None):
        embed = self._embed(text)
        await _edit_tutorial_panel(interaction, embed=embed, view=self)

    async def _goto_node(self, interaction: discord.Interaction, node: str, text: str | None = None):
        self.node = node
        self._build()
        await self._edit(interaction, text)

    def _make_nav(self, target: str):
        async def cb(interaction: discord.Interaction):
            await self._goto(interaction, target)
        return cb

    def _make_kind(self, kind: str):
        async def cb(interaction: discord.Interaction):
            await getattr(self, f"_kind_{kind}")(interaction)
        return cb

    async def _goto(self, interaction: discord.Interaction, target: str):
        if target == "__hub__":
            await _show_guild_hub(interaction, self.dest_key, self.portrait_url)
            return
        handler = getattr(self, f"_target_{target}", None)
        if handler is not None:
            await handler(interaction)
            return
        await self._goto_node(interaction, target)


_DWARF_TITLE = "🍺  Trpaslíci z Kazad'horu"
_DWARF_NODES = {
    "intro": {
        "text": "*Podsaditá parta trpaslíků u stolu zvedne korbele. Ten největší — "
                "rusý plnovous, nos jak brambora — na tebe zamává.*\n\n"
                "„Helehme se! Ty seš tu novej, co? **Herdek fagot**, vypadáš jak "
                "čerstvě vytaženej z kejdy!“",
        "opts": [("Já jsem…", "borin"), ("…mlčet", "borin")],
    },
    "reintro": {
        "text": "„Á, zas ty! **Herdek fagot**, dáš si eště jednu?“",
        "opts": [("Jo s chutí", "drink1"), ("Nepiju", "nodrink"), ("…", "nodrink")],
    },
    "borin": {
        "text": "„Já jsem **Borin**, tamhle **Thrain**, **Gundrik** a nejmenší z nás – "
                "**Dwalin**. Banda jak z Kazad'horu, heh!“\n\n"
                "„Jsme dobrodruzi, zrovna jako ty, chlapče. A máme tu železný pravidlo: "
                "**prvně chlast, pak práce!** Tak co, dáš si štamprli, než ti kejdy zmrznou?“",
        "opts": [("Jo s chutí", "drink1"), ("Nepiju", "nodrink"), ("…", "nodrink")],
    },
    "drink1": {
        "text": "*Borin ti naleje štamprli staré trpasličí pálenky — tak silné, že by "
                "probudila i mrtvýho gryfa. Pořádně tě to prohnalo.*",
        "opts": [("To je síla!", "drink2"), ("…", "drink2")],
    },
    "drink2": {
        "text": "„Heh! To je kvalitní trpasličí pálenka od našich bratří z **Kazad'horu**. "
                "Ne žádnej patok, co tu ta kočka rozlejvá.“",
        "opts": [("Kazad'hor?", "lore"), ("…mlčet", "lore")],
    },
    "lore": {
        "text": "„Ejhle kejhák, ty jsi o Kazad'horu fakt neslyšel?! Největší trpasličí "
                "město široko daleko!“\n\n"
                "„Hluboko v dole stejnýho jména — tam, kde kámen zpívá a kov se rodí. "
                "Náš domov, naše pýcha… naše špajzka na pivo!“",
        "opts": [("Jak se dostanu do Kazad'horu?", "teleport")],
    },
    "teleport": {
        "text": "„Jo, tvoje největší šance je koupit si jeden z těch nablýskanejch "
                "**teleportačních svitků**. Lidi je prodávaj draze, ale funguje to. "
                "Teda… pokud máš trochu štěstí.“",
        "opts": [("🧪 „Ta pálenka byla dobrá…“", "cha")],
    },
    "cha": {
        "kind": "cha", "button": "🧪 Zkusit to  ·  1d20 + CHA",
        "text": "*Pálenka ti ještě hřeje v krku. Možná kdybys trpaslíky správně upoval, "
                "ukápla by ti láhev na cestu…*",
    },
    "nodrink": {
        "text": "*Trpaslíci se napijí bez tebe.*\n\n"
                "„No jak chceš, tvoje smůla. Ty toho moc nenamluvíš, co? **Herdek fagot**, "
                "takovej tichej typ…“",
        "opts": [("Rozhlédnout se", "minihub")],
    },
    "minihub": {
        "text": "„Tak co ještě potřebuješ, chlapče?“",
        "opts": [("Potřebuju lepší zbraň", "zbran"),
                 ("Potřebuju práci", "prace"),
                 ("Odejít od trpaslíků", "farewell")],
    },
    "zbran": {
        "text": "„Eh, slyšel jsem, že **lumenijskej kovář** prodává základní vybavení… "
                "Šunt to je, ale poslouží.“\n\n"
                "„Jestli chceš pořádný železo, zajdi za nějakým trpasličím kovářem! "
                "Ti vědí, jak ukovat čepel, co ti neupadne po prvním švihu.“",
        "opts": [("Zpět", "minihub")],
    },
    "prace": {
        "text": "„A nech mě hádat — jsi zelenáč, na kterýho nezbyl úkol na nástěnce.“\n\n"
                "„Zkus **strážnici**, prej tam platěj slušně. Nebo se poptej lidí po městě — "
                "někdo vždycky potřebuje pomocnou ruku… nebo meč.“",
        "opts": [("Zpět", "minihub")],
    },
    "farewell": {
        "text": "„Tak se měj, chlapče! A někdy se zastav — ať z tebe není takovej "
                "němej balvan.“",
        "opts": [("Zpět do síně", "__hub__")],
    },
}


class DwarfDialogueView(NodeDialogueView):
    """Trpaslíci — pití/nepití, lore, CHA check o láhev, mini-hub."""
    TITLE = _DWARF_TITLE
    COLOR = 0xb9770e
    IMAGE = "npc_trpaslici.png"
    NODES = _DWARF_NODES

    async def _kind_cha(self, interaction: discord.Interaction):
        uid  = pkey(interaction.user.id)
        data = load_json(DATA_FILE, default={})
        prof = data.setdefault(uid, {})
        cha  = prof.get("stats", {}).get("CHA", 0)
        die  = random.randint(1, 20)
        total = die + cha
        cap = f"-# 🧪 Charisma — 1d20 + CHA → **{die}** + {cha} = **{total}**"
        already = prof.get("dwarf_bottle", False)
        if total >= 11 and not already:
            add_registered_item_to_profile(prof, "trpaslici_palenka", 1)
            prof["dwarf_bottle"] = True
            save_json(DATA_FILE, data)
            text = (f"{cap}  ✔️\n\n**+1 Trpasličí pálenka**\n\n"
                    "„Tak si vezmi láhev — na nás, na přátelství! Ať ti to zahřeje kejdy, "
                    "až budeš bloudit po světě.“")
        elif total >= 11 and already:
            text = (f"{cap}  ✔️\n\n„Ale ale, jednu láhev už u tebe vidím! "
                    "Nebuď chamtivec, chlapče. Heh!“")
        else:
            text = (f"{cap}  ❌\n\n„Taky že je to kvalita! Ale láhev si nech zajít chuť — "
                    "ta je jen pro nás, heh.“")
        await self._goto_node(interaction, "minihub", text)


async def _show_npc_trpaslici(interaction: discord.Interaction, dest_key: str, portrait_url: str | None = None):
    node  = "intro" if _npc_first_visit(interaction.user.id, "trpaslici") else "reintro"
    view  = DwarfDialogueView(dest_key, portrait_url, node=node)
    embed = view._embed()
    await _edit_tutorial_art(interaction, embed=embed, image_name=view.IMAGE, view=view)


# ── NPC: Muž s rohy (provokace → páka STR → odměna) ───────────────────────────
_HORNED_TITLE = "😈  Muž s rohy"
_HORNED_NODES = {
    "intro": {
        "text": "*U stolu sedí muž s démonními rohy, korbel v ruce. Když k němu "
                "přistoupíš, líně zvedne pohled.*\n\n**„Co chceš?“**",
        "opts": [("Jsem tu nový…", "r_new"), ("Čau.", "r_hi"), ("…mlčet.", "r_silent")],
    },
    "reintro": {
        "text": "*Sotva k němu zamíříš, protočí panenky.*\n\n„Zase ty? Co zas chceš.“",
        "opts": [("Jsi protivnej jak prdel.", "provoke"),
                 ("Nebudu tě rušit.", "__hub__"),
                 ("…mlčet.", "stare")],
    },
    "r_new":    {"text": "„To mě nezajímá. Odprejskni.“", "opts": [("(zůstat stát)", "escalate")]},
    "r_hi":     {"text": "„Tak vidíš, pozdravil jsi. Můžeš jít.“", "opts": [("(zůstat stát)", "escalate")]},
    "r_silent": {"text": "*Chvíli tě měří pohledem, pak taky mlčí a odvrátí zrak.*",
                 "opts": [("(zůstat stát)", "escalate")]},
    "escalate": {
        "text": "*Ani se nehneš. Přimhouří oči.*",
        "opts": [("Jsi protivnej jak prdel.", "provoke"),
                 ("Nebudu tě rušit.", "__hub__"),
                 ("…mlčet.", "stare")],
    },
    "provoke": {
        "text": "„Abych ti brzo nezlomil všechny kosti, co máš v těle. Zmiz mi z očí.“",
        "opts": [("Vsadím se, že jsi slaboch.", "challenge"), ("…mlčet.", "__hub__")],
    },
    "stare": {"text": "„Co je? Nezírej na mě tak.“", "opts": [("…mlčet.", "__hub__")]},
    "challenge": {
        "text": "*„Já ti ukážu, kdo je slaboch!“ Prudce se zvedne, připravený tě zmlátit — "
                "ale když zahlédne Arionin výraz, honem si to rozmyslí a zase dosedne.*\n\n"
                "**„Vyzývám tě na páku. Ukážu ti svou sílu.“**",
        "opts": [("Přijímám.", "duel"), ("Nechci.", "decline")],
    },
    "decline": {"text": "„A pak kdo je tu slaboch.“", "opts": [("Odejít", "__hub__")]},
    "duel": {"kind": "str_duel", "button": "💪 Zapřít se  ·  1d20 + STR",
             "button_style": discord.ButtonStyle.danger,
             "text": "*Opřete se lokty o stůl. Sevře ti dlaň jak svěrák a zakření se.*"},
    "reward": {"text": "…", "opts": [("A co odměna za výhru?", "reward_ask"), ("(Odejít)", "__hub__")]},
    "reward_ask": {"text": "„…Když ti dám odměnu, dáš mi pokoj?“",
                   "opts": [("Ano.", "reward_yes"), ("Ne.", "reward_no")]},
    "reward_no": {"text": "„Radši tě nechám být…“\n\n*Vražedný pohled v jeho očích "
                          "naznačuje, že by tu brzy mohlo dojít k tragédii.*",
                  "opts": [("Odejít", "__hub__")]},
    "duel_lose": {"text": "…", "opts": [("Odejít", "__hub__")]},
    "reward_done": {"text": "…", "opts": [("Odejít", "__hub__")]},
}


class HornedDialogueView(NodeDialogueView):
    """Muž s rohy — provokační strom, páka na STR, jednorázová odměna."""
    TITLE = _HORNED_TITLE
    COLOR = 0x922b21
    IMAGE = "npc_rohac.png"
    NODES = _HORNED_NODES

    async def _kind_str_duel(self, interaction: discord.Interaction):
        prof   = load_json(DATA_FILE, default={}).get(pkey(interaction.user.id), {})
        my_str = prof.get("stats", {}).get("STR", 0)
        my_die = random.randint(1, 20)
        my     = my_die + my_str
        npc    = random.randint(1, 20) + 3          # NPC bonus +3
        cap = f"-# 💪 Páka — ty **{my}** ({my_die}+{my_str} STR) vs. on **{npc}**"
        if my > npc:                                # remíza → NPC vyhrává
            await self._goto_node(interaction, "reward", f"{cap}  ✔️\n\n„…Ubohé. Odejdi pryč.“")
        else:
            await self._goto_node(interaction, "duel_lose", f"{cap}  ❌\n\n„Máš ruce jako párátka… Pche.“")

    async def _target_reward_yes(self, interaction: discord.Interaction):
        uid  = pkey(interaction.user.id)
        data = load_json(DATA_FILE, default={})
        prof = data.setdefault(uid, {})
        if not prof.get("rohac_reward"):
            add_gold(interaction.user.id, 30)
            prof["rohac_reward"] = True
            save_json(DATA_FILE, data)
            text = ("„A už mě nech být.“\n\n**+30 🪙**\n\n"
                    "*„Díky.“ Vezmeš zlato a otočíš se k odchodu.*")
        else:
            text = "„Už jsem ti dal dost. Zmiz.“"
        await self._goto_node(interaction, "reward_done", text)


async def _show_npc_rohac(interaction: discord.Interaction, dest_key: str, portrait_url: str | None = None):
    node  = "intro" if _npc_first_visit(interaction.user.id, "rohac") else "reintro"
    view  = HornedDialogueView(dest_key, portrait_url, node=node)
    embed = view._embed()
    await _edit_tutorial_art(interaction, embed=embed, image_name=view.IMAGE, view=view)


# Registr handlerů NPC (musí být až po definici funkcí)
_NPC_HANDLERS = {
    "runar":     _show_npc_runar,
    "trpaslici": _show_npc_trpaslici,
    "rohac":     _show_npc_rohac,
}


# ══════════════════════════════════════════════════════════════════════════════
# KROK 11 — Vstup do světa + přidělení role destinace
# ══════════════════════════════════════════════════════════════════════════════

# ID rolí pro destinace
DEST_ROLE_IDS = {
    "lumenie":     1479574022130892890,
    "aquion":      1479573952832733314,
    "draci_skala": 1479574079160979588,
}

# ID městských chat kanálů — sem hráč po tutoriálu dostane práva a přijde
# uvítání (dřív šlo zvlášť do #hub-* kanálů, ty už nejsou potřeba).
DEST_CHAT_CHANNEL_IDS = {
    "lumenie":     1485643091426676816,
    "aquion":      1485643326358290542,
    "draci_skala": 1485643414501462057,
}

_HUB_FOOTER = (
    "\n\n-# <:arion:1477303464781680772> Domluv se v chatu, kde se napojíš na příběh. "
    "Nový hráč začíná ve skupině. "
    "Metagaming tu neprováděj. "
    "**Don't dare a devil.**"
)

DEST_HUB_WELCOME = {
    "lumenie":     f'*„Lumenie.“* řekneš si pro sebe. Všechno ti připadá zvláštní.{_HUB_FOOTER}',
    "aquion":      f'*„Aquion.“* řekneš si pro sebe. Všechno ti připadá zvláštní.{_HUB_FOOTER}',
    "draci_skala": f'*„Dračí skála.“* řekneš si pro sebe. Všechno ti připadá zvláštní.{_HUB_FOOTER}',
}

class FinalEnterView(TutorialView):
    def __init__(self, dest_key: str, slot: str, character_id: str | None,
                 portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key     = dest_key
        self.slot         = slot
        self.character_id = character_id
        self.portrait_url = portrait_url
        self._entering = False
        self.enter_btn.label = {
            "lumenie": "Vstoupit do Lumenie",
            "aquion": "Vstoupit do Aquionu",
            "draci_skala": "Vstoupit na Dračí skálu",
        }[dest_key]

    @discord.ui.button(label="Vstoupit", style=discord.ButtonStyle.primary, emoji="🚪")
    async def enter_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        char = get_char(uid, self.slot)
        if char is None or char.get("id") != self.character_id or get_active_slot(uid) != self.slot:
            await interaction.response.send_message(
                "Pro dokončení tutoriálu přepni na postavu, se kterou jsi ho začal/a.", ephemeral=True)
            return
        if self._entering:
            await interaction.response.defer()
            return
        self._entering = True
        try:
            await interaction.response.defer()
            await _show_arrival_intro(interaction, self.dest_key, self.portrait_url, deferred=True)
            with use_slot(uid, self.slot):
                update_profile(uid, tutorial_world_entered=True)
        except Exception:
            self._entering = False
            raise

        # ── Přiřaď roli destinace ──────────────────────────────────────────
        role_id = DEST_ROLE_IDS.get(self.dest_key)
        if role_id:
            role = interaction.guild.get_role(role_id)
            if role:
                try:
                    await interaction.user.add_roles(role)
                except Exception as e:
                    logger.exception(f"[onboard] Nepodařilo se přidat roli destinace: {e}")

        # ── Auto-přiřazení questů (musí být před hub embedem) ─────────────
        assigned: list[tuple[str, str]] = []
        try:
            from src.core.dnd.quests import load_quests, save_quests, _remember_slot, _assigned_character

            # "Volání hvězdy" je hlavní main quest nad vším ostatním — dává se
            # jako jediný main všem hráčům při vstupu na server. Tady jde jen
            # o záchrannou síť, kdyby hráč tutoriál dokončil dřív, než mu ho
            # on_member_join stihl přidat.
            MAIN_QUEST = "Volání hvězdy"
            uid_int    = interaction.user.id
            quests     = load_quests()
            main_data  = quests.get(MAIN_QUEST)

            if main_data and not _assigned_character(main_data, uid_int, self.slot):
                _remember_slot(main_data, uid_int, self.slot)
                save_quests(quests)
                assigned.append((MAIN_QUEST, main_data.get("xp", "")))

            # Side quest podle zvolené destinace (Lumenie/Aquion/Dračí skála) —
            # sdílená logika z QuestsCog. notify=False, ať nepřijde DM navíc:
            # quest se stejně ukáže v uvítacím embedu níž v městském chatu.
            quests_cog = interaction.client.get_cog("QuestsCog")
            if quests_cog:
                with use_slot(uid_int, self.slot):
                    result = await quests_cog.assign_destination_quest(
                        interaction.user, self.dest_key, notify=False
                    )
                if result:
                    qname, qdata = result
                    assigned.append((qname, qdata.get("xp", "")))
            else:
                logger.warning("[onboard] QuestsCog není načtený — side quest podle destinace se nepřiřadil.")
        except Exception as e:
            logger.exception(f"[onboard] Auto-quest chyba: {e}")

        # ── Přidej hráče do chat kanálu + pošli uvítání (jedna zpráva) ────
        #    Dřív šlo uvítání zvlášť do #hub-* kanálu a do chatu jen holá věta.
        #    Teď je to sloučené: příchod hráče a uvítací embed v jedné zprávě
        #    v městském chatu, takže hub kanály nejsou potřeba.
        chat_channel_id = DEST_CHAT_CHANNEL_IDS.get(self.dest_key, 0)
        if chat_channel_id:
            chat_channel = interaction.guild.get_channel(chat_channel_id)
            if chat_channel:
                try:
                    await chat_channel.set_permissions(
                        interaction.user,
                        read_messages=True,
                        send_messages=True,
                    )
                    dest        = DESTINATIONS[self.dest_key]
                    city_name   = dest["name"]
                    preposition = "na" if self.dest_key == "draci_skala" else "v"

                    welcome = discord.Embed(
                        title=f"{dest['emoji']}  Vítej {preposition} {city_name}!",
                        description=DEST_HUB_WELCOME[self.dest_key],
                        color=dest["color"],
                    )
                    if assigned:
                        quest_lines = [
                            f"📜 **{qname}**" + (f"  ✨ {qxp}" if qxp else "")
                            for qname, qxp in assigned
                        ]
                        welcome.add_field(
                            name="📋 Přiřazené questy",
                            value="\n".join(quest_lines),
                            inline=False,
                        )
                    welcome.set_footer(text="⭐ Aurionis  ·  /quests — zobraz svoje questy")

                    # mention musí být v contentu, v embedu by hráče nepingnul
                    await chat_channel.send(
                        content=f"{interaction.user.mention} {dest['emoji']} "
                                f"*přichází do {dest['name']}.*",
                        embed=welcome,
                    )
                except Exception as e:
                    logger.exception(f"[onboard] Nepodařilo se přidat do chat kanálu: {e}")

        # Achievement se udělí úplně nakonec, až po uvítání v hubu i městském chatu.
        # "Vítej v Aurionisu" se dá jen za PRVNÍ dokončení tutoriálu (grant_achievement
        # je účtový a sám odmítne duplicitu, takže druhá postava ho už nedostane).
        # Oznámení jde do kanálu podle destinace, kam hráč zamířil.
        try:
            from src.core.dnd.achievements import grant_achievement, announce_achievement

            # Kanály příchodu podle destinace
            DEST_CHANNELS = {
                "lumenie":     1485643091426676816,
                "aquion":      1485643326358290542,
                "draci_skala": 1485643414501462057,
            }

            if grant_achievement(interaction.user.id, "Vítej v Aurionisu"):
                ch_id   = DEST_CHANNELS.get(self.dest_key)
                channel = interaction.channel
                if ch_id:
                    channel = (interaction.client.get_channel(ch_id)
                               or await interaction.client.fetch_channel(ch_id)
                               or interaction.channel)
                await announce_achievement(interaction.user, channel, "Vítej v Aurionisu")
        except Exception as e:
            logger.exception(f"[onboard] Nepodařilo se udělit tutorial achievement: {e}")


# ══════════════════════════════════════════════════════════════════════════════
# KROK 12 — Příjezd: Ulice
# ══════════════════════════════════════════════════════════════════════════════

async def _show_arrival_intro(interaction, dest_key, portrait_url, *, deferred=False):
    # ── První stránka — probuzení ──────────────────────────────────────
    embed = discord.Embed(
        title="✨ Za prahem",
        description=(
            "Překročíš práh a na okamžik tě oslepí světlo.\n\n"
            "Chvíli ti trvá, než se vzpamatuješ. Podíváš se na své ruce.\n\n"
            "*Takový… jsem byl vždy?*"
        ),
        color=0x2c3e50,
    )
    if portrait_url:
        embed.set_thumbnail(url=portrait_url)
    embed.set_footer(text="⭐ Aurionis")

    await _edit_tutorial_panel(interaction, deferred=deferred,
        embed=embed,
        view=ArrivalStreetView(dest_key=dest_key, portrait_url=portrait_url),
    )

class ArrivalStreetView(TutorialView):
    def __init__(self, dest_key: str, portrait_url: str | None = None):
        super().__init__(timeout=1800)
        self.dest_key    = dest_key
        self.portrait_url = portrait_url

    @discord.ui.button(label="Rozhlédnout se", style=discord.ButtonStyle.secondary, emoji="👁️")
    async def look_around(self, interaction: discord.Interaction, button: discord.ui.Button):
        dest = DESTINATIONS[self.dest_key]

        if self.dest_key == "lumenie":
            street_desc = (
                "Světlo se rozpustí a ty stojíš na dlážděné ulici.\n\n"
                "Modré lampy osvětlují cestu, zatímco "
                "vzduch voní po svíčkách a starém kameni. "
                "V dálce se tyčí **katedrála světla**, její věž je majestátní. "
                "Po **mostě přes řeku Auriel** proudí davy "
                "obchodníků, poutníků i bojovníků s cechovní pečetí.\n\n"
                "*Tohle je místo, kde každý slavný dobrodruh napsal první řádek svého příběhu.*\n\n"
                "*A ty právě píšeš ten svůj.*"
            )
        elif self.dest_key == "aquion":
            street_desc = (
                "Světlo zmizí a pod nohama zaskřípe dřevo mola.\n\n"
                "V Aquionu je klid, ale když se zaposloucháš, "
                "slyšíš rušnou tržnici z dálky. "
                "Kanály se třpytí v odrazu světýlek, zatímco opodál "
                "se tyčí **klášter mágů vody**.\n\n"
                "*Říká se, že tady se dá koupit cokoliv. I pravda. I lež.*\n\n"
                "*Záleží jen na tom, co si dovolíš hledat a kolik máš zrovna zlaťáků.*"
            )
        elif self.dest_key == "draci_skala":
            street_desc = (
                "Světlo povolí a ostrý horský vzduch tě přivítá jako facka.\n\n"
                "Pořád se tady pracuje, kamenné ulice ještě nemají ani jména "
                "a prochází tu spousta ozbrojených jedinců. "
                "Vysoko nad hradbami lítá drak, střeží pevnost, zatímco "
                "dole roste město, které se teprve učí být městem.\n\n"
                "*Každý ví, kdo tu vládne.*\n\n"
                "*A teď jsi tu i ty. Náhoda? Nebo ne?*"
            )
        else:
            street_desc = "*Svět se otevírá před tebou.*"

        embed = discord.Embed(
            title=f"{dest['emoji']}  {dest['name']}",
            description=street_desc,
            color=dest["color"],
        )
        if self.portrait_url:
            embed.set_thumbnail(url=self.portrait_url)
        embed.set_footer(text=f"⭐ Aurionis  ·  Vítej v {dest['name']}.")

        await _edit_tutorial_art(
            interaction, embed=embed, image_name=dest["image"], view=FirstStepView(),
        )


class FirstStepView(TutorialView):
    def __init__(self):
        super().__init__(timeout=1800)

    @discord.ui.button(label="Vykročit", style=discord.ButtonStyle.secondary, emoji="🚶")
    async def first_step(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = interaction.user.id
        slot = get_active_slot(uid)
        embed = discord.Embed(
            title="✨  Aurionis čeká",
            description=(
                "Uděláš první krok.\n\n"
                "Příběh se začíná psát a tentokrát jsi v něm ty."
            ),
            color=0xFFD700,
        )
        embed.set_footer(text="⭐ Aurionis")
        await _edit_tutorial_art(interaction, embed=embed, image_name=URL_TUTORIAL_END, view=None)
        with use_slot(uid, slot):
            update_profile(uid, tutorial_completed=True)


# ══════════════════════════════════════════════════════════════════════════════
# VAROVÁNÍ — před spuštěním tutoriálu
# ══════════════════════════════════════════════════════════════════════════════

async def send_tutorial_start(interaction, *, deferred=False, notice=None):
    if not deferred:
        await interaction.response.defer(ephemeral=True, thinking=True)
    embed = discord.Embed(
        title="✨ Volání Hvězdy",
        description=(
            "*Ticho a prázdno.. jsi ve své mysli, nebo putuješ nekonečným vesmírem?*\n\n"
            "Přemítáš o tom, co je pro tebe realita, a pak tě oslepí jasné světlo.\n\n"
            "**'Zdravím tě, Vyvolený...'**"
        ),
        color=0x233554,
    )
    poster = discord.Embed()
    poster_file = _attach(poster, URL_PLAKAT_HVEZDA)
    view = TutorialPartOneView(interaction.user.id)
    await interaction.edit_original_response(
        content=notice,
        embeds=[poster, embed] if poster_file else [embed],
        view=view,
        attachments=[poster_file] if poster_file else [],
    )
    _pending_tutorial_rolls.pop(view.identity, None)

class TutorialWarningView(TutorialView):
    """Statický embed v tutoriálovém kanálu — flow pokračuje jako ephemeral."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Spustit tutoriál", style=discord.ButtonStyle.success, emoji="✨", row=0, custom_id="onboard:start")
    async def start_tutorial(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_tutorial_start(interaction)

    @discord.ui.button(label="Převést postavu", style=discord.ButtonStyle.secondary, emoji="📜", row=0, custom_id="onboard:has_char")
    async def has_character(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="📜  Existující postava",
            description=(
                "Pokud přicházíš z jiného projektu Aurionis a máš hotovou postavu, "
                "napiš administrátorovi — ten ti postavu přesune.\n\n"
                "*Tutorial pro tebe není potřeba.*"
            ),
            color=0x95a5a6,
        )
        embed.set_footer(text="⭐ Aurionis  ·  Kontaktuj administrátora.")
        await interaction.response.send_message(embed=embed, ephemeral=True)


# ══════════════════════════════════════════════════════════════════════════════
# COG
# ══════════════════════════════════════════════════════════════════════════════

class Onboarding(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._validate_loadouts()

    def _validate_loadouts(self) -> None:
        """Ověří, že všechna item ID v loadoutech existují v items DB.

        Chytí překlepy (např. 'stredni_lektvar_many' místo '…_mana') hned při
        startu do logu, místo aby nová postava tiše dostala rozbitý item.
        """
        try:
            items_db = _loadout_items_db()
            if not items_db:
                return   # DB ještě nenačtená / prázdná — nekřič zbytečně
            for lid, loadout in LOADOUTS.items():
                for item_id, _qty in loadout.get("items", []):
                    if item_id not in items_db:
                        logger.warning(
                            "[onboard] loadout '%s' odkazuje na NEEXISTUJÍCÍ item '%s' "
                            "— nová postava ho nedostane!", lid, item_id)
        except Exception:
            logger.exception("[onboard] validace loadoutů selhala")

    @app_commands.command(name="setup-tutorial", description="Spusť úvodní tutorial Aurionisu")
    @local_admin()
    async def setup_tutorial(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        embed = discord.Embed(
            title="Vítej v Aurionisu",
            description=(
                "Turnaj Hvězdy byl vyhlášen. Jeho vítězi se splní jediné přání.\n\n"
                "V úvodu si vytvoříš postavu, vybereš výbavu a rozhodneš se, kam se vydáš. "
                "Zabere to přibližně **15 minut**."
            ),
            color=0xFFD700,
        )
        embed.set_footer(text="Aurionis · Act II")
        poster = discord.Embed()
        poster_file = _attach(poster, URL_PLAKAT_HVEZDA)
        embeds = [poster, embed] if poster_file else [embed]

        tutorial_channel = interaction.guild.get_channel(TUTORIAL_CHANNEL_ID)
        if tutorial_channel is None:
            tutorial_channel = await interaction.guild.fetch_channel(TUTORIAL_CHANNEL_ID)

        # Pokud existuje stará zpráva, edituj ji — jinak pošli novou
        msg_id = None
        try:
            stored = load_json(TUTORIAL_MSG_FILE, default={})
            msg_id = stored.get("message_id")
        except Exception:
            logger.exception('[onboard] potlačená chyba')

        previous_link = None
        if msg_id:
            try:
                old_msg = await tutorial_channel.fetch_message(msg_id)
            except discord.NotFound:
                pass
            else:
                if old_msg.author.id == interaction.client.user.id:
                    await old_msg.edit(embeds=embeds, view=TutorialWarningView(),
                                       attachments=[poster_file] if poster_file else [])
                    await interaction.followup.send("✅ Úvodní panel byl aktualizován.", ephemeral=True)
                    return
                previous_link = old_msg.jump_url
        new_msg = await tutorial_channel.send(
            embeds=embeds if poster_file else [embed], view=TutorialWarningView(),
            **({"file": poster_file} if poster_file else {}))
        save_json(TUTORIAL_MSG_FILE, {"message_id": new_msg.id})
        notice = f"✅ [Úvodní panel byl zveřejněn]({new_msg.jump_url})."
        if previous_link:
            notice += f" [Starý panel]({previous_link}) patří jiné aplikaci. Odeber ho z kanálu."
        await interaction.followup.send(notice, ephemeral=True)

    @app_commands.command(name="admin-class-give", description="[ADMIN] Přidělí hráči startovní vybavení třídy")
    @admin_only()
    @app_commands.describe(class_="Vyber třídu/loadout", player="Cíl hráče (prázdno = ty)")
    async def admin_class_give(
        self,
        interaction: discord.Interaction,
        class_: str,
        player: discord.User = None,
    ):
        await self.admin_loadout_give(interaction, loadout=class_, player=player)

    @app_commands.command(name="admin-loadout-give", description="[ADMIN] Přidělí hráči startovní vybavení třídy")
    @admin_only()
    @app_commands.describe(loadout="Vybrat třídu/loadout", player="Cíl hráče (prázdno = ty)")
    async def admin_loadout_give(
        self,
        interaction: discord.Interaction,
        loadout: str,
        player: discord.User = None,
    ):
        """Přidělí hráči startovní vybavení vybrané třídy."""
        target_user = player or interaction.user
        
        if loadout not in LOADOUTS:
            await interaction.response.send_message(
                f"❌ Neznámý loadout: `{loadout}`\n"
                f"Dostupné: {', '.join(LOADOUTS.keys())}",
                ephemeral=True,
            )
            return
        
        try:
            loadout_data = LOADOUTS[loadout]
            profiles = load_json(DATA_FILE, default={})
            ensure_active(target_user.id)
            profile = profiles.setdefault(pkey(target_user.id), {"rank": "F3"})
            
            for item_id, qty in loadout_data.get("items", []):
                add_registered_item_to_profile(profile, item_id, qty)
            
            save_json(DATA_FILE, profiles)
            
            embed = discord.Embed(
                title="✅  Loadout přidělen",
                description=(
                    f"**{target_user.mention}** ({loadout}) nyní má:\n\n"
                    + "\n".join((f"• {iid} ×{q}" if q > 1 else f"• {iid}") for iid, q in loadout_data.get("items", []))
                ),
                color=0x27ae60,
            )
            await interaction.response.send_message(embed=embed)
        except Exception as e:
            embed = discord.Embed(
                title="❌  Chyba",
                description=f"```\n{str(e)}\n```",
                color=0xe74c3c,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Onboarding(bot))
