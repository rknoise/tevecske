# TéVécske 📺

**Videók, zenék és fotók a gépről a TV-re, egy kattintással.** A telefonod lesz a távirányító.

A TéVécske egy kis Windowsos program. A TV-re nem kell semmit telepíteni: a gép DLNA-n szól a
TV-nek, hogy játssza le a fájlt, és ha a TV nem bírja a formátumot, menet közben átalakítja.

<p align="center">
  <img src="docs/telefon.jpg" width="280" alt="Távirányító a telefonon">
  &nbsp;&nbsp;
  <img src="docs/ablak.png" width="460" alt="A TéVécske ablaka a gépen">
</p>

Philips 58PUS7805/12 TV-n tesztelve (2020-as, Saphi). Más DLNA-képes TV-vel (LG, Samsung, Sony stb.)
valószínűleg ugyanígy működik.

## Mit tud?

**Lejátszás**
- 🎬 **Videó**: MP4, MKV, AVI, MOV, WMV, TS… Ami a TV-nek jó, az változtatás nélkül megy át (gyors tekerés), ami nem, azt ffmpeg-gel menet közben átalakítja. NVIDIA kártyán ezt NVENC-cel csinálja, egyébként a processzorral.
- 💬 **Felirat**: a videó melletti `.srt` / `.ass` / `.vtt` fájlt magától bekapcsolja (a magyart előnyben részesíti). A régi, ékezetes `cp1250` feliratokat is helyesen kezeli. Az MKV-ba épített szöveges feliratot is be tudja kapcsolni. Az **időzítés ±0,5 mp-es lépésekben** igazítható.
- 🔊 **Hangsáv-választás**: több hangsávos MKV-nál (például magyar vagy angol) választhatsz.
- ⏯ **Folytatás ott, ahol abbahagytad**: a következő megnyitáskor megkérdezi, hogy innen folytassa-e (például 14:20-tól).
- ⏭ **Következő rész magától**: sorozatnál a rész végén indul a mappa következő fájlja.
- 🎵 **Zene**: MP3, FLAC, M4A, WAV… A telefonon nagy albumborítóval jelenik meg, a mappa a lejátszási lista.
- 🖼 **Fotó-diavetítés**: a mappa képei egymás után, beállítható idővel. A nagy és elforgatott fotókat TV-barát JPEG-gé alakítja.

**Kényelem**
- 📱 **Távirányító a telefonon**: a gépen megjelenő QR-kódot beolvasod, és a telefonon böngészheted a könyvtárat, tekerhetsz, hangerőt állíthatsz, válthatsz feliratot vagy részt. Semmit nem kell telepíteni.
- 📚 **Könyvtár előnézeti képekkel**: a kedvenc mappáid (Filmek, Sorozatok…) gyorselérésben, a félbehagyott videókon csíkkal mutatja, hol tartasz.
- ⬆️ **Feltöltés a telefonról**: a telefonon felvett videót vagy fotót a weboldalon áthúzod, és már indíthatod is a TV-n.
- ⌨️ **Billentyűk** a gépen: szóköz a szünet, ←/→ a tekerés, ↑/↓ a hangerő, N/P a következő/előző.
- 🖱 **Ráhúzás**: a videót a TéVécske ikonjára húzod, és már megy is a TV-n.

## Mi kell hozzá?

| | |
|---|---|
| **Windows 10 / 11** | |
| **Python 3.8+** | <https://www.python.org/downloads/> (a Microsoft Store-os Python is jó). Külső csomag nem kell. |
| **ffmpeg** (erősen ajánlott) | Az átalakításhoz, a feliratokhoz és az előnézeti képekhez. Telepítés: `winget install Gyan.FFmpeg` |
| **DLNA-képes TV** | Ugyanazon a hálózaton, mint a gép. |

## Indítás

1. Töltsd le a repót (zöld **Code → Download ZIP** gomb), és csomagold ki.
2. Kattints duplán a **`TéVécske.cmd`** fájlra, vagy húzz rá egy videót.
3. **Tűzfal:** az első indításkor a Windows megkérdezi, hogy a Python fogadhat-e kapcsolatot. Engedélyezd a *Magánhálózaton*, különben a TV nem éri el a gépet. A program a **6881**-es TCP portot használja.
4. Az ablakban a **Mappa a könyvtárba…** gombbal vedd fel a filmes mappáidat, és olvasd be a QR-kódot a telefonnal.

Asztali ikonhoz hozz létre egy parancsikont a `pythonw.exe`-re ezzel a paraméterrel:
`-I "<mappa>\tevecske.pyw"`. Erre is rá lehet húzni a fájlokat.

Ha monitor nélküli gépen futtatnád, a `python tevecske.pyw --headless` csak a szervert és a telefonos felületet indítja.

## Biztonság

- A telefonos felületről **csak a könyvtárba felvett mappák** érhetők el. Új mappát felvenni csak a gépen lehet.
- A feltöltött fájlok a gép `Videók\TéVécske` mappájába kerülnek.
- A felületet bárki használhatja, aki ugyanazon a Wi-Fin van. Otthoni hálózatra készült, nyilvános Wi-Fin ne futtasd.

## Ha valami nem megy

- **Nem találja a TV-t:** a TV legyen bekapcsolva (a készenlét nem elég), és ugyanazon a hálózaton. Utána nyomd meg a **Keresés** gombot.
- **A TV-n nem indul el, vagy csak tölt:** valószínűleg a tűzfal blokkolja a Pythont. Nézd meg a *Windows Defender tűzfal → Alkalmazás engedélyezése* menüben.
- **Nincs hang, vagy nem játssza le:** a beállításoknál válaszd a **Mindig átalakítás** módot.
- **A telefon nem nyitja meg az oldalt:** a telefon is ugyanazon a Wi-Fin legyen, ne mobilneten.
- **Naplók:** `.cache\tevecske.log` és `.cache\ffmpeg.log` a program mappájában.

## Korlátok

- Csak Windowson teszteltem.
- A képes feliratokat (Blu-ray PGS, DVD) nem tudja bekapcsolni, csak a szövegeseket.
- Átalakított fájlnál a TV nem mondja meg az időt, ezért a program becsüli. Pár másodperccel eltérhet. A tekerés ilyenkor 2–3 másodpercig tart, mert az átalakítás újraindul.
- Streamingszolgáltatások (HBO Max, Netflix stb.) videóit nem tudja kivetíteni, mert azok másolásvédettek.
- Amíg a TV-n megy valami, a gépen futnia kell a programnak.

## Köszönet

Az ötletet és a DLNA-s alapot az [mp3pintyo/acestream](https://github.com/mp3pintyo/acestream) projekt adta.

## Licenc

MIT – lásd [LICENSE](LICENSE).
