# Fájl a TV-re

Helyi videófájlok lejátszása a smart TV-n DLNA-n keresztül, egy kis ablakos programmal Windowson.
A TV-re nem kell semmit telepíteni: a gép egy kis HTTP szerverrel adja a videót, és DLNA-n
(UPnP AVTransport) szól a TV-nek, hogy játssza le.

Philips 58PUS7805/12 TV-n tesztelve (2020-as, Saphi rendszerű). Más DLNA-képes TV-vel
(LG, Samsung, Sony stb.) valószínűleg ugyanígy működik.

Az ötletet és a DLNA-s módszert az [mp3pintyo/acestream](https://github.com/mp3pintyo/acestream) projekt adta.

## Mit tud?

- Fájl kiválasztása tallózással, vagy a videót egyszerűen rá kell húzni a program ikonjára.
- A TV-t magától megtalálja a hálózaton, és legközelebb is azt választja.
- **Lejátszás**, **Szünet / Folytatás**, **Leállítás**.
- **Idősáv** és **±30 mp** gombok a tekeréshez.
- **Automatikus mód**: az ffprobe megnézi a fájlt, és eldönti, mit kell vele csinálni:

| Fájl | Mit csinál | Tekerés |
|---|---|---|
| MP4 / MKV / TS, H.264 vagy H.265, AAC/AC3/MP3 hanggal | változtatás nélkül küldi át | a programból és a TV távirányítójával is |
| jó a kép, de a hang nem megy a TV-n (pl. DTS), vagy AVI-ban van a H.264 | a kép marad, a hang AAC lesz | a programból |
| régi formátum (XviD/DivX AVI, WMV, 10 bites H.264 stb.) | ffmpeg-gel menet közben H.264 + AAC-re alakítja (NVIDIA kártyán NVENC-cel, különben processzorral) | a programból |

## Mi kell hozzá?

| | |
|---|---|
| **Windows 10 / 11** | |
| **Python 3.8+** | <https://www.python.org/downloads/> (a Microsoft Store-os Python is jó). A `python`/`pythonw` legyen a PATH-on. Külső csomag nem kell, csak a beépített tkinter. |
| **ffmpeg** (ajánlott) | Az átalakításhoz és a fájlok vizsgálatához. Telepítés: `winget install Gyan.FFmpeg`. Nélküle csak az eredeti fájl mód működik. |
| **DLNA-képes TV** | Ugyanazon a helyi hálózaton, mint a gép. |

## Használat

1. Kapcsold be a TV-t.
2. Kattints duplán a **`Fájl a TV-re.cmd`** fájlra, vagy húzz rá egy videót.
3. Válaszd ki a fájlt, és nyomd meg a **Lejátszás a TV-n** gombot.

**Tűzfal:** az első indításkor a Windows megkérdezheti, hogy a Python fogadhat-e kapcsolatot
a hálózatról. Engedélyezd a *Magánhálózaton*, különben a TV nem éri el a gépet. A program a
**6881**-es TCP portot használja.

Asztali ikon: hozz létre egy parancsikont a `pythonw.exe`-re ezzel a paraméterrel:
`-I "<mappa>\fajl_a_tv_re.pyw"`. Erre is rá lehet húzni a videót.

## Ha valami nem megy

- **Nem találja a TV-t:** a TV legyen bekapcsolva (a készenlét nem elég), és ugyanazon a hálózaton legyen. Utána nyomd meg a **Keresés** gombot.
- **A TV-n nem indul el, vagy csak tölt:** valószínűleg a tűzfal blokkolja a Pythont. Nézd meg a *Windows Defender tűzfal → Alkalmazás engedélyezése* menüben.
- **Nincs hang, vagy nem játssza le a fájlt:** válaszd a *Mód* listában az **Átalakítás ffmpeg-gel** lehetőséget, és küldd el újra.
- **Az ffmpeg hibáit** a program ide írja: `%TEMP%\fajl_a_tv_re_ffmpeg.log`.

## Korlátok

- Csak Windowson teszteltem.
- Felirat egyelőre nem megy át a TV-re.
- Átalakított fájlnál a TV nem mondja meg az időt, ezért a program becsüli. Pár másodperccel eltérhet.
- Streamingszolgáltatások (HBO Max, Netflix stb.) videóit nem tudja kivetíteni, mert azok másolásvédettek. Ezekhez a TV saját alkalmazása vagy egy streaming eszköz kell.
- Amíg a TV-n megy a videó, a gépnek és a programnak futnia kell.

## Licenc

MIT – lásd [LICENSE](LICENSE).
