# Dotykacka Alerts v2

Bot odczytujący Dotykačka API v2, z trwałą bazą SQLite i powiadomieniami Telegram. Nie zapisuje danych w POS. Przeznaczony dla jednej chmury i jednego czatu.

## Coolify
Ustaw zmienne (bez danych domyślnych):
- DOTYPOS_REFRESH_TOKEN
- DOTYPOS_CLOUD_ID
- TELEGRAM_BOT_TOKEN
- TELEGRAM_CHAT_ID
- TELEGRAM_ALLOWED_USERS (opcjonalnie: przecinkowa lista ID użytkowników Telegram, zalecana dla grup)
- DATA_DIR=/data; skonfiguruj trwały wolumen pod /data; nie usuwaj dotychczasowych plików JSON
- INTERWAL_SEKUND=60
- RESTAURANT_NAME=Gospoda Dzikie Fiołki
- PROG_RABATU_PROCENT=5 (ściśle powyżej)
- PROG_WYPLATY_KW=100
- PROG_RABATOW_DZIEN=150
- STORNO_PO_MINUTACH=30
- STORNA_NA_GODZINE=5
- REPORT_TIME=21:30 (Europe/Warsaw)
- REGISTER_CLOSE_CHECK_TIME= (opcjonalna kontrola zamknięcia kasy, domyślnie wyłączona; ustaw HH:MM po godzinach działalności)
- INITIAL_LOOKBACK_HOURS=48
- ALERT_HISTORY=0 (pierwszy odczyt zapisuje historię bez masowej wysyłki alertów historycznych)

Przy zmianie wersji zatrzymaj starego bota; używaj jednej repliki (jeden konsument Telegram getUpdates). Domyślnie bot automatycznie usuwa aktywny webhook Telegram podczas uruchamiania pollingu (bez porzucania oczekujących aktualizacji). Używaj wyłącznie dedykowanego bota; TELEGRAM_DELETE_WEBHOOK=0 wyłącza automatyczne usuwanie. Nie mylić go z webhookiem Dotykački. Przenieś stary wolumen i wykonaj kopię zapasową. Dane są synchronizowane według versionDate z nakładającym się oknem oraz trwałym checkpointem. Migracja importuje identyfikatory już wysłanych alertów oraz znane ilości. Pierwsze uruchomienie bez checkpointu nie wykryje zdarzeń starszych niż INITIAL_LOOKBACK_HOURS. W razie przerwy następna synchronizacja wraca do ostatniego udanego odczytu.

## Funkcje
Storna rachunków i pozycji, zwroty, późne storna, storna po opłaceniu (na podstawie dostępnej historii), zmniejszenie ilości, rabat >5%, sprzedaż za 0, cena poniżej najniższej znanej taryfy katalogowej, rozchód, KW, KP, brak opisu KW, seria małych KW, dzienna suma rabatów i seria storn. Alert ceny oznacza odchylenie do weryfikacji, nie dowód ręcznej zmiany. Zdarzenia wynikające z podziału/przeniesienia rachunku są filtrowane konserwatywnie. Nie ma alertów zmiany metody płatności, otwartych rachunków ani braku sprzedaży.

Raport o 21:30 zawiera dane do ostatniego udanego odczytu; nie obejmuje przyszłej sprzedaży po 21:30. Płatności netto liczone z SALE/REFUND, odrębnie od paragonów. Brak danych nie jest dowodem braku zdarzeń. Informacja o pracowniku jest identyfikatorem przypisanym przez POS, a nie gwarancją kto faktycznie wykonał korektę.

Komendy: /dzisiaj /wczoraj /storna /rabaty /kasa /status /help. Dane tylko w skonfigurowanym czacie. Ustaw listę dozwolonych użytkowników, jeśli grupa nie jest wyłącznie administracyjna. Bot nie wymaga praw zapisu w POS.

## Test
Python 3.12, standardowa biblioteka, systemowa baza IANA stref czasowych (w obrazie Docker tzdata). Lokalnie na Windows zainstaluj pakiet tzdata.
    python -m unittest -v
Testy nie łączą się z realną kasą ani Telegramem.

## Ograniczenia
API zwraca stan po synchronizacji; przejściowe zmiany pozycji między odczytami nie zawsze są obserwowalne. Cena/ilość przed anulowaniem jest znana tylko jeśli odebrano wcześniej odpowiedni stan. Telegram nie oferuje idempotencyjnego sendMessage: po niejednoznacznym zerwaniu połączenia możliwa jest ponowna wysyłka. Rozliczenia kasowe, rzeczywisty czas kuchni i monitor POS Actions wymagają weryfikacji dostępnych danych/uprawnień oraz dodatkowej konfiguracji. Przed produkcją zweryfikuj typy i znaki płatności, dokumenty i pola na danych testowych własnej chmury.
