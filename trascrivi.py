# /// script
# requires-python = ">=3.10"
# dependencies = ["faster-whisper", "av<17"]
# ///
"""
Trascrive una canzone e crea il testo sincronizzato (.lrc) da caricare in gestione.
Si usa sul PC, non sulla VPS (Whisper occupa qualche GB di RAM).

  uv run trascrivi.py audio/canzone.m4a [altre...]

Crea audio/canzone.lrc. Se il file contiene anche un video (es. registrazioni OBS), crea pure
audio/canzone-solo-audio.m4a, molto più leggero: è quello da caricare.
Il primo avvio scarica il modello (1,6 GB). Il testo va sempre riletto: sul cantato Whisper sbaglia.
"""

import argparse
import os

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")          # su alcune reti il protocollo Xet si blocca
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

MAX_CHARS = 60     # i versi più lunghi vengono divisi in due


def split_lines(words):
    """Un segmento di Whisper [(inizio, fine, testo)] come versi [(inizio, testo)], divisi solo se troppo lunghi."""
    text = "".join(w[2] for w in words).strip()
    if not text:
        return []
    if len(text) <= MAX_CHARS or len(words) < 2:
        return [(words[0][0], text[:1].upper() + text[1:])]

    def score(i):   # meglio dopo la punteggiatura o una pausa, e vicino alla metà
        left = "".join(w[2] for w in words[:i]).strip()
        return ((left[-1:] in ",;:.?!…") * 0.3 + min(words[i][0] - words[i - 1][1], 1) * 0.5
                - abs(len(left) / len(text) - 0.5))
    cut = max(range(1, len(words)), key=score)
    return split_lines(words[:cut]) + split_lines(words[cut:])


def stamp(t):
    c = round(t * 100)
    return "[%02d:%02d.%02d]" % (c // 6000, c // 100 % 60, c % 100)


def strip_video(src):
    """Se c'è una traccia video copia il solo audio AAC, senza ricodifica. Restituisce il nuovo file o None."""
    import av
    with av.open(src) as i:
        if not i.streams.video or not i.streams.audio or i.streams.audio[0].codec_context.name != "aac":
            return None
        dst = os.path.splitext(src)[0] + "-solo-audio.m4a"
        a = i.streams.audio[0]
        with av.open(dst, "w", format="ipod", options={"movflags": "+faststart"}) as o:
            out = o.add_stream_from_template(a)
            for pkt in i.demux(a):
                if pkt.dts is not None:
                    pkt.stream = out
                    o.mux(pkt)
    return dst


def main():
    ap = argparse.ArgumentParser(description="Crea il testo sincronizzato .lrc di una canzone")
    ap.add_argument("file", nargs="+")
    ap.add_argument("--lingua", default="it")
    ap.add_argument("--modello", default="large-v3-turbo", help="nome o cartella del modello Whisper")
    ap.add_argument("--sovrascrivi", action="store_true", help="rifà i .lrc già esistenti")
    args = ap.parse_args()

    from faster_whisper import WhisperModel
    model = None
    for src in args.file:
        dst = os.path.splitext(src)[0] + ".lrc"
        if os.path.exists(dst) and not args.sovrascrivi:
            print("%s esiste già (usa --sovrascrivi per rifarlo)" % dst)
            continue
        light = strip_video(src)
        if light:
            print("%s contiene un video: creato %s" % (src, light))
        if model is None:
            print("Carico il modello…", flush=True)
            model = WhisperModel(args.modello, device="cpu", compute_type="int8",
                                 cpu_threads=max(1, (os.cpu_count() or 4) - 2))
        segments, _ = model.transcribe(light or src, language=args.lingua, word_timestamps=True,
                                       condition_on_previous_text=False)
        lines = [v for s in segments for v in split_lines([(w.start, w.end, w.word) for w in s.words])]
        with open(dst, "w", encoding="utf-8", newline="\n") as f:
            f.writelines("%s %s\n" % (stamp(t), s) for t, s in lines)
        print("Creato %s (%d versi). Rileggilo prima di pubblicarlo." % (dst, len(lines)))


if __name__ == "__main__":
    main()
