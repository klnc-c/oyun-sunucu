# Oyun aktarma sunucusu: ayni oda kodundaki telefonlarin paketlerini iletir.
# Oyunu oda kuran telefon yonetir (no 1); sunucu sadece tasir.
import asyncio
import os
import random
import struct
import time

from aiohttp import web, WSMsgType

ODA_KISI = 6        # oda basina gercek oyuncu (kuran dahil)
ODA_SINIR = 50      # ayni anda en fazla oda
KUYRUK_SINIR = 600  # bu kadar paket biriken (cok yavas) baglanti kapatilir

odalar = {}  # kod -> Oda
toplam = {"giden": 0, "gelen": 0}  # sayac: sunucu acildigindan beri (bayt)
bitenler = []  # son 10 odanin ozeti


def say(oda, yon, boyut):
    toplam[yon] += boyut
    if oda is not None:
        oda.sayac[yon] += boyut


def ozet(oda):
    dk = max(time.time() - oda.basla, 1) / 60
    mb = oda.sayac["giden"] / 1e6
    return "en cok %d kisi, %.1f dk, giden %.2f MB (saatte %.0f MB), gelen %.2f MB" % (
        oda.en_cok, dk, mb, mb * 60 / dk, oda.sayac["gelen"] / 1e6)


class Uye:
    def __init__(self, ws):
        self.ws = ws
        self.oda = None
        self.kuyruk = asyncio.Queue()
        self.gorev = asyncio.create_task(self.yaz())

    async def yaz(self):
        try:
            while True:
                veri = await self.kuyruk.get()
                if veri is None:
                    break
                if isinstance(veri, str):
                    await self.ws.send_str(veri)
                    boyut = len(veri.encode("utf-8"))
                else:
                    await self.ws.send_bytes(veri)
                    boyut = len(veri)
                say(self.oda, "giden", boyut)
        except Exception:
            pass
        await self.ws.close()

    def gonder(self, veri):
        if self.kuyruk.qsize() > KUYRUK_SINIR:
            self.kapat()
            self.gorev.cancel()
            asyncio.create_task(self.ws.close())
            return
        self.kuyruk.put_nowait(veri)

    def kapat(self):
        self.kuyruk.put_nowait(None)


class Oda:
    def __init__(self, surum, kuran, acik=False, boy="1"):
        self.acik = acik  # hizli oyna: kodsuz katilima acik mi
        self.boy = boy
        self.surum = surum
        self.uyeler = {1: kuran}
        self.sonraki = 2
        self.basla = time.time()
        self.en_cok = 1
        self.sayac = {"giden": 0, "gelen": 0}


def yeni_kod():
    while True:
        kod = str(random.randint(1000, 9999))
        if kod not in odalar:
            return kod


async def ana_sayfa(request):
    kisi = sum(len(o.uyeler) for o in odalar.values())
    return web.Response(text="Sunucu acik. Oda: %d  Kisi: %d\n" % (len(odalar), kisi))


async def sayac(request):
    satir = ["Toplam giden %.2f MB, gelen %.2f MB" % (toplam["giden"] / 1e6, toplam["gelen"] / 1e6)]
    satir += ["Acik oda: " + ozet(o) for o in odalar.values()]
    satir += ["Biten oda: " + b for b in reversed(bitenler)]
    return web.Response(text="\n".join(satir) + "\n")


async def bul(request):
    surum = request.query.get("surum", "")
    boy = request.query.get("boy", "1")
    uygun = [(len(o.uyeler), k) for k, o in odalar.items()
             if o.acik and o.surum == surum and o.boy == boy and len(o.uyeler) < ODA_KISI]
    # En dolu oda once: oyuncular dagilmasin
    return web.json_response({"kod": max(uygun)[1] if uygun else ""})


async def baglanti(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=65536)
    await ws.prepare(request)
    mod = request.query.get("mod", "")
    surum = request.query.get("surum", "")
    kod = request.query.get("kod", "")

    hata = ""
    if mod == "kur":
        if len(odalar) >= ODA_SINIR:
            hata = "Sunucu dolu"
    elif mod == "katil":
        oda = odalar.get(kod)
        if oda is None:
            hata = "Oda bulunamadı"
        elif oda.surum != surum:
            hata = "Sürüm farklı, oyunu güncelle"
        elif len(oda.uyeler) >= ODA_KISI:
            hata = "Oda dolu"
    else:
        hata = "Geçersiz istek"
    if hata:
        await ws.send_json({"t": "hata", "neden": hata})
        await ws.close()
        return ws

    uye = Uye(ws)
    if mod == "kur":
        kod = yeni_kod()
        no = 1
        oda = Oda(surum, uye, request.query.get("acik") == "1", request.query.get("boy", "1"))
        odalar[kod] = oda
    else:
        no = oda.sonraki
        oda.sonraki += 1
        oda.uyeler[no] = uye
        oda.en_cok = max(oda.en_cok, len(oda.uyeler))
    uye.oda = oda
    uye.gonder('{"t":"oda","kod":"%s","id":%d}' % (kod, no))
    if no != 1:
        uye.gonder('{"t":"geldi","id":1}')
        oda.uyeler[1].gonder('{"t":"geldi","id":%d}' % no)

    try:
        async for msj in ws:
            if msj.type == WSMsgType.BINARY:
                say(oda, "gelen", len(msj.data))
            if msj.type == WSMsgType.TEXT:
                if no == 1 and msj.data == "kapat":
                    oda.acik = False  # mac basladi
                continue
            if msj.type != WSMsgType.BINARY or len(msj.data) < 4:
                continue
            # Ilk 4 bayt: gelen pakette hedef, giden pakette gonderen
            paket = struct.pack("<i", no) + msj.data[4:]
            if no == 1:
                hedef = struct.unpack_from("<i", msj.data)[0]
                for i, u in list(oda.uyeler.items()):
                    if i == 1:
                        continue
                    if hedef == 0 or hedef == i or (hedef < 0 and i != -hedef):
                        u.gonder(paket)
            elif 1 in oda.uyeler:
                oda.uyeler[1].gonder(paket)
    finally:
        uye.kapat()
        oda.uyeler.pop(no, None)
        if no == 1:
            # Oda kuran cikti: oda kapanir
            if odalar.get(kod) is oda:
                del odalar[kod]
                bitenler.append(ozet(oda))
                del bitenler[:-10]
            for u in list(oda.uyeler.values()):
                u.kapat()
        elif 1 in oda.uyeler:
            oda.uyeler[1].gonder('{"t":"gitti","id":%d}' % no)
    return ws


app = web.Application()
app.router.add_get("/", ana_sayfa)
app.router.add_get("/ws", baglanti)
app.router.add_get("/bul", bul)
app.router.add_get("/sayac", sayac)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
