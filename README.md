# Trainspotter

Mapa pociągów w Polsce na żywo. Backend udostępnia jedno API, które zwraca pozycje
pociągów w zadanym obszarze. Pozycja pochodzi z GPS, jeśli źródło jest dostępne,
a w przeciwnym razie jest szacowana na podstawie danych PKP PLK i WKD.

## Uruchomienie lokalne (venv)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload
```

Aplikacja działa pod adresem http://localhost:8000, a dokumentacja API pod http://localhost:8000/docs.
Przy pierwszym starcie rozkład (~27 MB) jest pobierany i importowany w tle, co trwa kilka sekund.
Do tego czasu API odpowiada `503`.

Testy:

```bash
.venv/bin/python -m pytest
```

## Docker / Podman

```bash
podman compose up --build      # albo: docker compose up --build
```

Dane (baza SQLite z rozkładem) są trzymane w wolumenie `trainspotter-data`.

Geolokalizacja w przeglądarce wymaga HTTPS (albo `localhost`). Przy wdrożeniu
na serwer postaw przed kontenerem reverse proxy z TLS.

## PWA

Aplikację można zainstalować na telefonie lub komputerze („Dodaj do ekranu głównego” / ikona instalacji
w pasku adresu). Instalacja i service worker wymagają HTTPS (wyjątek: `localhost`).

- `frontend/manifest.webmanifest`: nazwa, kolory, ikony (w tym maskowalna dla Androida).
- Wersja frontendu to skrót zawartości katalogu `frontend/`, liczony przez serwer. Zastępuje `{{version}}` w `index.html`
  i `sw.js`, trafia do adresów `app.js?v=…` i `style.css?v=…` oraz do nagłówka `X-App-Version` każdej odpowiedzi.
  Gdy serwer ma nowszą wersję, aplikacja w tle przeładowuje się sama, a używana pokazuje pasek „Odśwież”.
- `frontend/sw.js`: powłoka aplikacji (HTML, JS, CSS, ikony) jest pobierana z sieci, a z keszu tylko bez połączenia.
  Kesz zawiera zawsze komplet plików jednej wersji.
  Wersjonowany Leaflet jest keszowany na stałe. Dane `/api/` i kafelki mapy zawsze idą do sieci.
- Ikony są generowane z `frontend/icons/icon.svg` (ImageMagick), np.
  `magick -background none -density 300 frontend/icons/icon.svg -resize 192x192 frontend/icons/icon-192.png`.
  Wersja maskowalna i `apple-touch-icon` to ten sam rysunek bez zaokrąglonych rogów.
- Favicon ma osobny, pogrubiony rysunek (`frontend/icons/favicon.svg`), czytelny w 16 px;
  `frontend/favicon.ico` zawiera rozmiary 16, 32 i 48 px wyrenderowane z tego pliku.

## API

| Endpoint | Opis |
|---|---|
| `GET /api/v1/trains?bbox=minLon,minLat,maxLon,maxLat[&at=ISO][&include_bus=true]` | Pociągi w obszarze jako GeoJSON `FeatureCollection` |
| `GET /api/v1/trains/{trainId}` | Szczegóły kursu: stacje z czasami planowymi i rzeczywistymi, opóźnieniami i postępem, kształt trasy, bieżąca pozycja |
| `GET /api/v1/search?q=…` | Wyszukiwanie stacji i pociągów (nazwa, numer, `KW-77426`) |
| `GET /api/v1/follow?carrier=IC&number=8312[&date=YYYY-MM-DD]` | Kurs o dokładnym numerze – do linków „Udostępnij” |
| `GET /api/v1/stations/{stationId}` | Stacja (nazwa, współrzędne) |
| `GET /api/v1/nearest-track?lat=…&lon=…` | Najbliższy punkt linii kolejowej z ruchem pasażerskim i odległość do niego (do 100 km) |
| `GET /api/v1/coverage` | Prostokąt obejmujący wszystkie linie kolejowe z rozkładu, także zagraniczne – ogranicza oddalanie mapy |
| `GET /api/v1/sources` | Stan źródeł danych |
| `GET /api/v1/health` | Healthcheck |

Każdy pociąg ma w `properties.position`:

- `accuracy`: `gps` albo `estimated`,
- `source`: identyfikator źródła (`gtfs-schedule`, `plk-opendata-mkuran`, `wkd-mkuran`, `gps-kd`, `gps-lka`, `gps-kml`),
- `observedAt`: czas pomiaru GPS albo ostatniego zdarzenia potwierdzonego przez PLK,
- `estimate.basedOn`: `confirmed` (ostatni przejazd potwierdzony), `forecast` (prognoza PLK lub WKD) albo `schedule` (sam rozkład).

`status` przyjmuje wartości `moving`, `at_stop`, `held` i `unknown` (pozycja z GPS bez informacji o postoju). `held` oznacza, że PLK od ponad
10 minut nie potwierdziło przejazdu przez następną stację, więc pociąg jest pokazywany na niej.

## Położenie użytkownika

Po uruchomieniu mapa centruje się na położeniu użytkownika, w przybliżeniu obejmującym najbliższą linię kolejową
(co najmniej 1,5 km wokół). Położenie jest stale zaznaczone różową kropką z okręgiem dokładności.
Automatyczne ustalanie położenia trwa najwyżej 5 s (bez czasu na odpowiedź na pytanie o zgodę). Do tego czasu
i po jego przekroczeniu mapa pokazuje widok zapisany w adresie URL albo okolice Poznania. Położenie znalezione później
jest tylko zaznaczane, bez przesuwania mapy. Przycisk ◎ szuka położenia przez najwyżej 20 s.
Linki do pociągu lub stacji otwierają wskazany obiekt. Dotknięcie mapy przed ustaleniem położenia wyłącza
automatyczne kadrowanie, a przycisk ◎ włącza je ponownie.

## Jak to działa

Serwer pobiera dane w tle, ale pozycje pociągów liczy tylko na żądanie. Każde zapytanie wykonuje poniższe kroki tylko dla zadanego bbox:

1. Indeks R-tree w SQLite wybiera kursy, których trasa przecina bbox i które o tej porze mogą jechać.
2. Feedy live (PLK i WKD, po jednym pliku) są pobierane w tle: co 30 s, gdy ktoś używa aplikacji,
   i co 5 min, gdy nikt (`TS_LIVE_FEED_IDLE_REFRESH_S`). Zapytanie od razu dostaje ostatnie pobrane dane, a czeka (do 5 s)
   tylko wtedy, gdy nie ma żadnych aktualnych. Pobranie jest warunkowe (ETag).
3. Pozycja jest interpolowana po kształcie toru (`shapes.txt`) między stacjami,
   z czasami rzeczywistymi lub prognozowanymi.
4. Źródła GPS są odpytywane tylko wtedy, gdy ich zasięg przecina bbox. Świeży odczyt GPS (do 3 min) zastępuje estymację.
   Zapytanie czeka na GPS najwyżej 0,3 s. Potem zwraca `gpsPending: true`, a aplikacja ponawia je po 2 s.
   Feedy GPS mają własne identyfikatory kursów, więc pojazd jest przypisywany do kursu po numerze pociągu (KD, KMŁ)
   albo po relacji i najbliższej szacowanej pozycji (ŁKA). Odczyt dalej niż 3 km od trasy kursu jest odrzucany,
   a pojazdy bez dopasowania nie są pokazywane.

Przy bbox o przekątnej powyżej 150 km działa tryb `overview`: interpolacja po linii prostej, bez źródeł GPS.

Rozkład jest odświeżany w tle, gdy baza jest starsza niż 24 h. Import działa w osobnym procesie. Do czasu jego zakończenia używana jest stara baza,
chyba że aktualizacja aplikacji zmieniła jej schemat – wtedy API odpowiada `503` do końca importu.

## Źródła danych

- Rozkład: [mkuran.pl/gtfs – Polish Trains](https://mkuran.pl/gtfs/) (dane PKP PLK, warunki ponownego wykorzystania PKP PLK i KM).
- Perony i tory (`platform`, `track` przy postojach i na tablicy stacji) pochodzą z rozkładu. PLK nie udostępnia ich na żywo,
  a pola w `updates.json` to kopia rozkładu, więc zmiany peronu nie są widoczne. Przy braku danych, w tym dla WKD
  i objazdów, mają wartość `null`.
- Dane live: `updates.json` z tego samego serwisu (CC BY 4.0 + warunki PKP PLK).
  Bywa, że feed nie aktualizuje się przez ponad godzinę. Feed starszy niż 15 min jest pomijany i system przechodzi na sam rozkład.
- WKD: rozkład `wkd.zip` i prognozy odjazdów `wkd.pb` (GTFS-RT) z tego samego serwisu (CC0). Rozkład trafia do tej samej
  bazy z prefiksem `WKD_`. Gdy nie da się go pobrać, używany jest poprzedni plik, a bez niego import pomija WKD.
  Feed nie potwierdza przejazdów i pomija minięte przystanki, dlatego pociągi WKD nie mają stanu `held`,
  a opóźnienie na minionych przystankach jest odtwarzane z najbliższej prognozy.
- Podkład: OpenStreetMap, tory: OpenRailwayMap.
- GPS: Koleje Dolnośląskie, Łódzka Kolej Aglomeracyjna i Koleje Małopolskie (GTFS-RT, przez katalog
  [Otwarte Dane Transportowe](https://odt.org.pl/pl/data)). Do dopasowania służą rozkłady GTFS tych przewoźników.
  Login w domyślnym adresie rozkładu KD to publiczny dostęp testowy ze
  [strony przewoźnika](https://kolejedolnoslaskie.pl/rozklady-gtfs/). KD zastrzega, że może go zmienić.
  Kolejne źródło dodaje się do `SOURCES` w `app/gps/gtfs_rt.py`.

## Konfiguracja

Zmienne środowiskowe `TS_*`, patrz `app/config.py`. Najważniejsze: `TS_DATA_DIR`,
`TS_LIVE_FEED_CACHE_TTL_S`, `TS_WKD_GTFS_URL`, `TS_WKD_LIVE_FEED_URL`, `TS_GPS_CACHE_TTL_S`, `TS_{KD,LKA,KML}_{POSITIONS,TIMETABLE}_URL`, `TS_OVERVIEW_MODE_MIN_DIAG_KM`, `TS_MAX_ASSUMED_DELAY_S`.
