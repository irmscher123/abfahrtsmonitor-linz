import time
import aiohttp
import voluptuous as vol
import logging
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import selector

DOMAIN = "linz_ag_monitor"
_LOGGER = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
    "Accept": "application/json"
}

class LinzAGFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self.found_stops = {}

    async def _get_json(self, url, params):
        """GET mit Zertifikatsprüfung; nur bei ungültigem Zertifikat Fallback ohne Prüfung."""
        session = async_get_clientsession(self.hass)
        timeout = aiohttp.ClientTimeout(total=15)
        for ssl_verify in (True, False):
            try:
                async with session.get(url, params=params, headers=HEADERS, ssl=ssl_verify, timeout=timeout) as response:
                    if response.status != 200:
                        return None
                    return await response.json(content_type=None)
            except aiohttp.ClientConnectorCertificateError as err:
                if not ssl_verify:
                    raise
                _LOGGER.warning("Linz AG: SSL-Zertifikat ungültig (%s) – Suche ohne Zertifikatsprüfung", err)
        return None

    def _clean_name(self, text):
        """Entfernt Orts-Präfixe nur am Anfang, lässt sie am Ende stehen."""
        if not text: return "Unbekannt"
        
        text = text.strip()
        
        # Ort-Präfixe (Stadt + Komma/Leerzeichen) NUR am ANFANG entfernen
        prefixes = [
            "Linz/Donau, ", "Linz/Donau ",
            "Leonding, ",
            "Steyregg, ",
            "Traun OÖ, ", "Traun OÖ ",
            "Bergham b.Linz, ",
            "Linz, ", "Linz "
        ]
        
        for p in prefixes:
            if text.startswith(p):
                text = text[len(p):]
                break
                
        # Eigene Behandlung für „JKU | “
        if text.startswith("JKU | "):
            if text.strip() == "JKU |":
                text = "Universität"
            else:
                text = text[len("JKU | "):]
        
        # Störende Suffixe bei Fahrtrichtungen entfernen
        text = text.replace(" - Traun OÖ", "").replace(" - Steyregg", "").replace(" - Bergham b.Linz", "")
        
        if text == "Linz/Donau": text = "Linz"
        if text == "Traun OÖ": text = "Traun"
        
        return text.strip(" ,-")

    def _extract_stop_id(self, p):
        """Extrahiert die echte numerische ID (z.B. 60400001) aus dem API-Salat."""
        raw_id = p.get("id", "")
        stop_id = raw_id
        # Sucht im String A=1@...L=60400001@... nach der eigentlichen ID
        if "L=" in raw_id:
            for part in raw_id.split("@"):
                if part.startswith("L="):
                    stop_id = part[2:]
                    break
        
        if not stop_id:
            stop_id = p.get("stateless")
            
        return stop_id

    # Mittelpunkt Linz und Umkreis für die Liste aller Haltestellen des Netzes
    ALL_CENTER = (48.3064, 14.2858)
    ALL_RADIUS = 25000
    ALL_CACHE_SECONDS = 6 * 3600

    async def _load_all_stops(self):
        """Holt einmal alle Haltestellen im Raum Linz (eine Abfrage, ca. 250 kB) und merkt sie sich 6 Stunden."""
        cache = self.hass.data.setdefault(f"{DOMAIN}_stop_list", {})
        if cache.get("stops") and time.time() - cache.get("at", 0) < self.ALL_CACHE_SECONDS:
            return cache["stops"]
        lat, lon = self.ALL_CENTER
        params = {
            "sessionID": "0",
            "locationServerActive": "1",
            "outputFormat": "JSON",
            "coord": f"{lon}:{lat}:WGS84[dd.ddddd]",
            "max": "5000",
            "inclFilter": "1",
            "type_1": "STOP",
            "radius_1": str(self.ALL_RADIUS),
        }
        try:
            data = await self._get_json("https://www.linzag.at/static/XML_COORD_REQUEST", params)
        except Exception as err:  # noqa: BLE001 – Liste ist nur eine Komfortfunktion
            _LOGGER.warning("Linz AG: Haltestellenliste nicht abrufbar (%s)", err)
            return None
        pins = (data or {}).get("pins", [])
        if isinstance(pins, dict):
            pins = [pins]
        raw = []
        for p in pins:
            if str(p.get("type", "")).upper() != "STOP":
                continue
            stop_id = self._extract_stop_id(p)
            full = p.get("desc") or p.get("name")
            if stop_id and full:
                raw.append((str(stop_id), full, self._clean_name(full)))
        if not raw:
            return None
        # Gleich lautende Namen (z. B. "Hauptplatz") mit dem Ort unterscheiden
        counts = {}
        for _, _, clean in raw:
            counts[clean] = counts.get(clean, 0) + 1
        stops, seen = {}, set()
        for stop_id, full, clean in raw:
            label = clean
            if counts[clean] > 1 and "," in full:
                label = f"{clean} ({full.split(',')[0].strip()})"
            if stop_id in stops or label in seen:
                continue
            seen.add(label)
            stops[stop_id] = {"display": label, "clean": clean}
        cache["stops"], cache["at"] = stops, time.time()
        return stops

    async def async_step_user(self, user_input=None):
        """Erster Schritt: Liste aller Haltestellen mit Suchfeld; ohne Liste die bisherige Auswahl."""
        stops = await self._load_all_stops()
        if not stops:
            return await self.async_step_search_menu()
        self.found_stops = stops
        return await self.async_step_pick()

    async def async_step_search_menu(self, user_input=None):
        """Ausweichweg: Auswahl zwischen Text- und Kartensuche."""
        return self.async_show_menu(
            step_id="search_menu",
            menu_options=["text_search", "map_search"]
        )

    async def async_step_pick(self, user_input=None):
        """Eine Haltestelle aus der Liste wählen – Tippen filtert die Liste sofort."""
        errors = {}
        if user_input is not None:
            if user_input.get("map"):
                return await self.async_step_map_search()
            value = str(user_input.get("stop") or "").strip()
            if value in self.found_stops:
                return await self._create_for(value)
            if value:
                # Nicht aus der Liste gewählt: als Suchbegriff bei der LINZ AG nachsehen
                error = await self._search_api_text(value)
                if not error:
                    return await self.async_step_select()
                errors["base"] = error
            else:
                errors["base"] = "no_stop_selected"

        options = [
            selector.SelectOptionDict(value=stop_id, label=info["display"])
            for stop_id, info in sorted(self.found_stops.items(), key=lambda kv: kv[1]["display"].lower())
        ]
        return self.async_show_form(
            step_id="pick",
            data_schema=vol.Schema({
                vol.Optional("stop"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        custom_value=True,
                        sort=False,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional("map", default=False): selector.BooleanSelector(),
            }),
            errors=errors,
        )

    async def _create_for(self, stop_id):
        """Eintrag für die gewählte Haltestelle anlegen."""
        stop_info = self.found_stops[stop_id]
        # Doppelte Einrichtung derselben Haltestelle verhindern
        await self.async_set_unique_id(str(stop_id))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=stop_info["clean"],
            data={"stop_id": stop_id, "name": stop_info["clean"]}
        )

    async def _search_api_text(self, search_term):
        """Sucht über den klassischen Namen."""
        url = "https://www.linzag.at/static/XML_STOPFINDER_REQUEST"
        params = {
            "sessionID": "0",
            "locationServerActive": "1",
            "type_sf": "any",
            "name_sf": search_term,
            "outputFormat": "JSON",
            "coordOutputFormat": "WGS84[dd.ddddd]",
            "limit": "60"
        }
        
        try:
            data = await self._get_json(url, params)
            if data is None:
                return "cannot_connect"
            points = data.get("stopFinder", {}).get("points", [])
            
            if isinstance(points, dict):
                points = [points]

            self.found_stops = {}
            seen_names = set()
            
            for p in points:
                # Hier wird nun die saubere, 8-stellige ID geholt!
                stop_id = self._extract_stop_id(p)
                stop_name = p.get("name")
                
                if stop_id and stop_name:
                    clean_name = self._clean_name(stop_name)
                    if clean_name and clean_name not in seen_names:
                        seen_names.add(clean_name)
                        self.found_stops[stop_id] = {
                            "display": clean_name,
                            "clean": clean_name
                        }

            if not self.found_stops:
                return "no_stops_found"
            return None
            
        except Exception as e:
            _LOGGER.error("Linz AG Textsuche Fehler: %s", e)
            return "cannot_connect"

    async def _search_api_coords(self, lat, lon, radius):
        """Sucht über die GPS Umkreissuche der Linz AG."""
        url = "https://www.linzag.at/static/XML_COORD_REQUEST"
        params = {
            "sessionID": "0",
            "locationServerActive": "1",
            "outputFormat": "JSON",
            "coord": f"{lon}:{lat}:WGS84[dd.ddddd]",
            "max": "50",
            "inclFilter": "1",
            "type_1": "STOP",
            "radius_1": str(int(radius))
        }
        
        try:
            data = await self._get_json(url, params)
            if data is None:
                return "cannot_connect"
            pins = data.get("pins", [])
            
            if isinstance(pins, dict):
                pins = [pins]

            self.found_stops = {}
            seen_names = set()
            
            for p in pins:
                if str(p.get("type", "")).upper() == "STOP":
                    # Hier wird nun die saubere, 8-stellige ID geholt!
                    stop_id = self._extract_stop_id(p)
                    stop_name = p.get("desc") or p.get("name")
                    
                    if stop_id and stop_name:
                        clean_name = self._clean_name(stop_name)
                        if clean_name and clean_name not in seen_names:
                            seen_names.add(clean_name)
                            
                            dist = p.get("distance")
                            display_name = f"{clean_name} ({dist}m)" if dist else clean_name
                            
                            self.found_stops[stop_id] = {
                                "display": display_name,
                                "clean": clean_name
                            }

            if not self.found_stops:
                return "no_stops_found"
            return None
            
        except Exception as e:
            _LOGGER.error("Linz AG Umkreissuche Fehler: %s", e)
            return "cannot_connect"

    async def async_step_text_search(self, user_input=None):
        """Schritt 2a: Klassische Textsuche."""
        errors = {}
        if user_input is not None:
            error = await self._search_api_text(user_input["search_term"])
            if error:
                errors["base"] = error
            else:
                return await self.async_step_select()

        return self.async_show_form(
            step_id="text_search",
            data_schema=vol.Schema({
                vol.Required("search_term"): str,
            }),
            errors=errors,
        )

    async def async_step_map_search(self, user_input=None):
        """Schritt 2b: Die neue Suche über die interaktive Karte."""
        errors = {}
        if user_input is not None:
            lat = user_input["location"]["latitude"]
            lon = user_input["location"]["longitude"]
            radius = user_input["location"]["radius"]
            
            error = await self._search_api_coords(lat, lon, radius)
            if error:
                errors["base"] = error
            else:
                return await self.async_step_select()

        default_loc = {
            "latitude": self.hass.config.latitude,
            "longitude": self.hass.config.longitude,
            "radius": 500
        }

        return self.async_show_form(
            step_id="map_search",
            data_schema=vol.Schema({
                vol.Required("location", default=default_loc): selector.LocationSelector(
                    selector.LocationSelectorConfig(radius=True, icon="mdi:map-marker-radius")
                ),
            }),
            errors=errors,
        )

    async def async_step_select(self, user_input=None):
        """Schritt 3: Das Dropdown-Menü mit den gefundenen Haltestellen."""
        if user_input is not None:
            return await self._create_for(user_input["stop_id"])

        dropdown_options = {
            stop_id: info["display"] for stop_id, info in self.found_stops.items()
        }
        sorted_stops = dict(sorted(dropdown_options.items(), key=lambda item: item[1]))

        return self.async_show_form(
            step_id="select",
            data_schema=vol.Schema({
                vol.Required("stop_id"): vol.In(sorted_stops),
            }),
        )
