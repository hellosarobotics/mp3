# Riproduttore MP3 via QR code

Un QR code stampato apre una pagina con un player audio. Da un'area di gestione protetta da password
si caricano gli mp3, si ascoltano e si stampano i relativi QR code.

```
QR  ->  https://mp3.sa-robotics.com/p/visita-guidata   ->  riproduce visita-guidata.mp3
```

Leggero: un solo file Python (`app.py`), libreria standard più `qrcode` (pura Python, per i QR in SVG).
Occupa poche decine di MB di RAM.

## Installazione sulla VPS (Debian/Ubuntu)

1. Nel pannello DNS di Aruba crea un record **A** `mp3.sa-robotics.com` → IP della VPS.
2. Copia la cartella sul server ed esegui l'installer:
   ```bash
   scp -r app.py install.sh root@IP_VPS:/root/mp3player/
   ssh root@IP_VPS
   cd /root/mp3player && sudo bash install.sh
   ```
   oppure, direttamente dal repository:
   ```bash
   git clone https://github.com/hellosarobotics/mp3.git && cd mp3 && sudo bash install.sh
   ```
3. Lo script chiede la password dell'area di gestione e un'email per il certificato HTTPS.
4. Apri **https://mp3.sa-robotics.com/gestione**.

L'installer:
- installa Python e certbot; usa il nginx già presente aggiungendo solo un nuovo sito
  per il dominio, senza modificare gli altri (se trova apache attivo usa invece quello);
- crea l'utente di sistema `mp3player`, il servizio systemd `mp3player` e il proxy verso la porta 8090;
- attiva l'HTTPS con Let's Encrypt (se il DNS punta già alla VPS);
- si può rilanciare per aggiornare `app.py`: configurazione, password, audio e HTTPS restano invariati.

Altri comandi:
```bash
sudo bash install.sh --password     # cambia la password
journalctl -u mp3player -f          # log
systemctl restart mp3player         # riavvio
```

## Uso dell'area di gestione

- **Carica**: trascina un file audio, scrivi il **titolo** (resta come lo scrivi, con maiuscole e accenti:
  è quello mostrato nel player e nella stampa) e controlla il **nome nel link**, generato in minuscolo
  dal titolo (es. `visita-guidata`), poi premi *Carica*.
  Formati accettati: **mp3, m4a (AAC), wav**, riconosciuti dal contenuto e non dall'estensione
  (un memo vocale m4a rinominato .mp3 viene accettato). OGG, FLAC, WMA ecc. vanno convertiti in mp3.
- **Sostituisci**: carica un file con lo stesso nome e conferma: il QR già stampato resta valido.
- **Modifica titolo**: cambia il titolo senza toccare link e QR.
- **Aggiungi testo / Testo ✓**: testo che scorre durante l'ascolto, con il verso corrente evidenziato.
  Si carica un file `.lrc`, `.srt` o `.txt`, oppure si scrive il testo e si segnano i tempi ascoltando l'audio.
  Sostituendo l'audio il testo resta: se la durata cambia, va risincronizzato.
- **Stampa QR**: apre un foglio A4 con titolo e testo modificabili e tre dimensioni del QR.
- **Scarica QR**: file SVG vettoriale, adatto alla tipografia.
- **Elimina**: rimuove l'audio e il suo testo; i QR già stampati per quel nome mostreranno "Contenuto non disponibile".

## Testo automatico con Whisper (sul PC)

```bash
uv run trascrivi.py audio/canzone.m4a
```
Crea `audio/canzone.lrc`, da rileggere e poi caricare con il pulsante **Aggiungi testo**. Se il file contiene
un video (es. registrazioni OBS) crea anche `canzone-solo-audio.m4a`, molto più leggero: è quello da pubblicare.
Il primo avvio scarica il modello (1,6 GB). Sul cantato Whisper sbaglia qualche parola: controlla sempre il testo.

## File sul server

| Percorso | Contenuto |
|---|---|
| `/opt/mp3player/app.py` | applicazione |
| `/var/lib/mp3player/audio/` | i file audio, i testi `.lrc` e `titoli.json` (da includere nei backup) |
| `/etc/mp3player.env` | configurazione (dominio, password cifrata, limite upload 100 MB) |

## Prova in locale

```bash
pip install qrcode
printf 'unapassword' | python app.py --hash-password     # copia il risultato
ADMIN_PASSWORD_HASH=... python app.py
```
Apri http://127.0.0.1:8090/gestione

## Sicurezza

- Password salvata solo come hash PBKDF2; sessione in cookie firmato `HttpOnly`, `Secure`, `SameSite=Lax`.
- Dopo 5 tentativi errati l'IP viene bloccato per 15 minuti.
- Il servizio gira con un utente dedicato senza privilegi e può scrivere solo nella cartella degli audio.
- Non esiste un elenco pubblico degli audio: si raggiungono solo conoscendo il link (cioè dal QR).
