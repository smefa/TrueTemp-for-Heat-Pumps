# TrueTemp

🇬🇧 [Read this in English](README.md)

**Din värmepump styrs ofta av utomhustemperaturen vilket inte återspeglar behovet inne. TrueTemp lär den att
välja rätt — så att huset faktiskt håller den temperatur du har bett om.**

Support på [Discord](https://discord.gg/6VmjrXA4h)

---

## Problemet

De flesta värmepumpar styrs av en "värmekurva": de läser av utetemperaturen
och räknar ut hur hårt de ska jobba enligt en fast formel. Den formeln kollar
aldrig om huset faktiskt är tillräckligt varmt — så är den lite fel, förblir
den lite fel hela vintern, utan att det finns något att justera.

TrueTemp är ett gratis tillägg till Home Assistant som löser det. Det
tittar på din faktiska innetemperatur och justerar tyst och stilla den
utetemperatur som din värmepump tror på, så att pumpens egen logik landar på
temperaturen du faktiskt vill ha. Det här räknar tillägget ut helt själv,
utifrån ditt eget hus, på några dagar — det finns inga inställningar att
skruva på.

---

## Funktioner

- 🧠 **Lär sig helt automatiskt** — inga värden att ställa in, ingen
  expertkunskap krävs.
- 🎯 **Ger temperaturen du bett om**, även när värmepumpens egen kurva
  inte gör det.
- 🏠 **Läser av mer än ett rum** (valfritt) — kombinera upp till fem givare,
  antingen som medelvärde för att jämna ut en enskild givares brus, eller
  inställt på att styra efter det kallaste rummet så att det inte gömmer sig
  bakom ett varmt genomsnitt.
- 🔒 **Säkert som standard** — installeras i ett rent "titta men inte röra"-
  läge och visar vad den *skulle* göra innan den gör något alls. Stäng av den
  när du vill, så kör pumpen precis som förut.
- 💶 **Kan sänka elräkningen** (valfritt) — .flyttar värmen till billigare
  timmar om du kopplar in en elprissensor (t.ex. Nord Pool), utan att du
  märker någon skillnad i huset. Som standard sänker den också värmen om det inte behövs och du sparar även på det.
- ☀️💨 **Tar hänsyn till sol och vind** (valfritt) — för hus där solen
  faktiskt värmer rummet, eller där drag är ett riktigt problem.
- 🔥 **Kan pausa värmen när braskaminen eller solen värmer huset**
  (valfritt, beta) — se [Braskamin och överskottsvärme](#braskamin-och-överskottsvärme)
  för vilka utgångar som stöds och vilken inställning pumpen behöver.
- 🌡️ **Hjälper huset nå ett nytt börvärde** — anpassar värmen tillfälligt när
  du ändrar önskad innetemperatur och återgår sedan till vanlig reglering.
- 🧳 **[Semesterläge](#semesterläge)** (valfritt) — lägg in en eller flera
  namngivna resor, en gång eller återkommande, och låt TrueTemp räkna ut
  exakt när den ska börja värma igen, så att huset är varmt precis till att
  du kommer hem.
- 📊 **[Egen kontrollpanel](docs/card.png)** — ett färdigt kort som visar vad
  tillägget gör och varför.
- 🔌 **Fungerar med de flesta värmepumpar** — allt som krävs är en pump som
  läser av en ute eller innegivare, vilket nästan alla gör.

---

## Har du en äldre värmepump som inte går att styra smart?

Vissa värmepumpar saknar app, molntjänst och all form av koppling mot Home
Assistant — bara en hårt inkopplad utegivare. TrueTemp behöver
ändå ett sätt att lämna sitt uträknade värde till pumpen.

**[Ohm on WiFi Plus](https://www.ohmigo.io/product-page/ohm-on-wifi-plus)
från Ohmigo** löser precis det. Det är en liten WiFi-enhet som tar över
värmepumpens befintliga utegivare och låter dig (eller TrueTemp)
bestämma vilken temperatur pumpen ska tro att det är ute. Har du en äldre
pump utan egen smart funktion är det här enklaste sättet att göra den
styrbar — och TrueTemp kan prata direkt med enheten, utan någon
extra ihopkoppling.

OBS! Vissa pumpar KAN vara känsliga för att inställningar som skrivs "nöter ut" minnet. Vi skriver så få uppdateringar som möjligt men det kan vara värt att notera. En OhmOnWifi har inte det problemet.

---

## Har du en nyare värmepump med egen kurvförskjutning?

Många nyare värmepumpar (till exempel NIBE) har istället en egen inställning
för att förskjuta värmekurvan uppåt eller nedåt — ofta kallad
**"förskjutning"** eller **"heat curve offset"**. Har din pump en sådan kan
TrueTemp skriva sitt uträknade värde dit direkt, istället för att
låtsas vara utegivaren. Du väljer det ena eller det andra sättet under
**Utgående sensorer** i tilläggets inställningar — inte båda,
eftersom de skulle kompensera samma sak två gånger.

**NIBE: sänk filtreringstiden.** NIBE räknar ut framledningstemperaturen
från ett medelvärde av utetemperaturen, inte från det aktuella värdet. Hur
långt medelvärdet är ställer du in under **Filtreringstid** (meny 4.9.2).
Med lång filtreringstid
reagerar pumpen timmar för sent på det TrueTemp skickar — det gäller både
Ohm on WiFi och kurvförskjutning. TrueTemp tar redan hänsyn till hur trögt
huset är, så pumpen behöver inte göra det en gång till. Ställ in **0 h**
om du använder Ohm on WiFi och **högst 1 h** om du använder
kurvförskjutning.

**Andra märken:** många värmepumpar har en liknande inställning, till
exempel "utetemperaturfilter", "dämpning", "medelvärdestid" eller
"byggnadens tröghet". Leta efter den i manualen och ställ in den så kort
som möjligt enligt samma regel.

---

## Har din värmepump eller dina termostatventiler en egen rumsgivare?

Vissa värmepumpar och termostatiska ventiler (TRV:er) styrs istället av en
egen `climate`-entitet i Home Assistant med sitt eget börvärde, kopplad till
en rumsgivare — inte av en utekurva. Har du en sådan kan TrueTemp skriva sitt
uträknade börvärde dit direkt, istället för att låtsas vara utegivaren eller
justera en kurvförskjutning. Precis som de två andra sätten väljer du det här
under **Utgående sensorer** i tilläggets inställningar — bara ett av de tre
sätten åt gången, av samma anledning som ovan.

---

## Installation

<!-- ha-marketplace:exclude-start -->
<a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=smefa&repository=TrueTemp-for-Heat-Pumps&category=integration" target="_blank">
  <img src="https://my.home-assistant.io/badges/hacs_repository.svg" alt="Öppna din Home Assistant-instans och lägg till repositoryt i Marketplace.">
</a>

Home Assistant 2026.11 och senare har **Marketplace** inbyggt, och den ersätter
HACS.

1. Gå till **Inställningar → Marketplace** i Home Assistant.
2. Första gången läser du varningen och väljer **I understand the risks and agree**
   (godkänn varningen).
3. Sök upp **TrueTemp**. Finns den inte i katalogen väljer du **Add from link**
   (Lägg till från länk) och anger `https://github.com/smefa/TrueTemp-for-Heat-Pumps`.
4. Välj **Install** (Installera). Integrationer går direkt vidare till
   installationsguiden, utan omstart.
5. Svara på frågorna nedan.

Har du en äldre version än 2026.11? Lägg till repositoryt i HACS som anpassat
repository (kategorin **Integration**) och starta sedan om Home Assistant.

Har du redan installerat TrueTemp via HACS? Då flyttas den automatiskt till
Marketplace när du uppdaterar till 2026.11 och får fortsatt uppdateringar.

<!-- ha-marketplace:exclude-end -->

Du får svara på fyra enkla frågor:

- **Vilken givare mäter rummet du vill mäta i?** Undvik en källare,
  en plats i direkt solljus eller ett dragigt hörn — det är den här
  avläsningen allt annat lärs utifrån.
  Glöm inte att öppna alla termostater i rummet med givaren fullt.
  Du kan lägga till upp till fyra extra givare direkt här (eller senare i
  inställningarna) och välja om TrueTemp ska räkna medelvärde eller styra
  efter det kallaste rummet.
- **Vilken utegivare ska användas?** Din egen sensor om du har en, annars
  fungerar en väderleksrapport ok.
- **Vilken temperatur vill du ha inomhus?**
- **Radiatorer, golvvärme eller båda?** Används bara de första dagarna,
  tills tillägget har mätt hur just ditt hus svarar.

Låt sedan TrueTemp skicka värdet vidare åt dig — till din OhmOnWifi,
eller till en `number`-entitet i Home Assistant som är kopplad till
värmepumpens ingång för utetemperatur.

**Inget ändras förrän du säger till.** Direkt efter installationen tittar
TrueTemp bara på och räknar — den visar vad den *skulle* skicka till
pumpen utan att faktiskt skicka det. Slå på den med TrueTemp-brytaren
när du känner dig redo, och stäng av den igen när som helst utan några
konsekvenser.

### Fler inställningar — allt valfritt

Allt nedan är valfritt och kan hoppas över helt:

- **Extra innegivare** — kombinera upp till fyra till med den ovan, antingen
  som medelvärde eller inställt på att styra efter det kallaste rummet.
- **Kontroll av innegivare** — undviker att lita på en givare som slutat
  rapportera. Du kan välja hur länge TrueTemp väntar innan den räknas som otillgänglig.
- **Braskamin / överskottsvärme** — låter värmen ta en paus när kaminen
  värmer huset. Av som standard; se säkerhetsinformationen nedan.
- **Kompensering för sol och vind** — för hus där det här faktiskt
  påverkar rummet du mäter i.
- **Agera på väderprognosen** — börjar värma lite hårdare innan en kallfront
  eller tilltagande vind hinner fram, så att huset inte behöver svalna först.
  Den delen lägger alltid till värme, tar aldrig bort. Solen fungerar tvärtom:
  den håller tillbaka värme innan solen hinner fram, så att huset inte blir
  för varmt när solens egen värme kommer.
- **Elprisbesparing** — flytta värmen bort från dygnets dyraste timmar.
- **Vart resultatet ska skickas** — antingen som en låtsad utegivare (en
  entitet i Home Assistant och/eller en direktkoppling mot en Ohm on WiFi- /
  Ohmigo-enhet, se ovan), direkt till pumpens egen kurvförskjutning om den
  har en sådan (se ovan), eller till en egen `climate`-entitet med
  rumsgivare, för pumpar och TRV:er som har en sådan (se ovan).
- **Lokal loggning** — en detaljerad loggfil på din egen dator, för den som
  vill gräva i siffrorna, samt en separat historik över uppdateringsfel.
  Inget skickas någonstans.

---

## Braskamin och överskottsvärme

Eldar du i braskaminen? Slå på **Braskamin / överskottsvärme** under
**Inställningar > Sol, vind, värme och elpris** så kan
TrueTemp pausa värmen när huset redan är varmt och låta den återupptas när
huset svalnar. Inställningen är av som standard. Solen kan ge samma effekt när
**Sol** är aktiverat.

**Innan du testar:** vid styrning via pumpens utetemperatur skickar TrueTemp
**25 °C** och pumpen måste vara inställd på att stoppa rumsvärmen under
**25 °C**. Vid kurvförskjutning och önskad rumstemperatur begär TrueTemp
istället entitetens lägsta värmenivå (vilket drar ner värmen men inte kan
garantera ett fullständigt stopp). Varmvattnet påverkas inte.

Det här är en betafunktion som fortfarande behöver provas i ett riktigt hus.
Detaljer finns i den
[tekniska dokumentationen](docs/TECHNICAL.md#fireplace-and-solar-excess-heat)
(på engelska).

---

## Semesterläge

Ska du resa bort? Semesterläge sänker värmen medan du är borta och räknar
sedan själv ut exakt när återuppvärmningen måste börja, så att huset är
varmt precis till att du kommer hem — inte en timme för tidigt eller för
sent.

Du lägger in en eller flera namngivna **planer** istället för bara en enda
resa. Varje plan slås av och på för sig och upprepas på ett av tre sätt:

- **En gång** — start- och slutdatum, för en specifik resa.
- **Varje vecka** — t.ex. "fredag 18:00 till måndag 07:00", för stugan
  varje helg.
- **Varje år** — t.ex. "1–14 juli", för den årliga sommarsemestern (går
  även att lägga över ett årsskifte).

Planerna hanteras i ett eget kontrollkort, skilt från huvudkortet, där du
lägger till, redigerar, tar bort och ändrar ordning på dem (går även att
göra under tilläggets egna inställningar, utan kortet). Utöver planlistan
finns en huvudbrytare (**Semesterläge**) som slår av alla planer på en
gång oavsett vilka som är påslagna var för sig — perfekt för "jag kom hem
tidigare".

Så fungerar det:

1. Vid startögonblicket sänks målet till planens egen sänkningstemperatur
   i ett enda steg.
2. TrueTemp räknar ut när återuppvärmningen måste starta utifrån hur
   snabbt just ditt hus historiskt har värmts upp — samma mätning som
   resten av tillägget bygger på — istället för att gissa på en fast
   uppvärmningstid. Det gör att huset hinner bli varmt utan att tvinga
   fram tilläggsvärme i värmepumpen.
3. Huset är tillbaka på din vanliga temperatur klockan 15:00 vid planens
   slutdatum. Räcker inte tiden till en skonsam återuppvärmning börjar den
   istället direkt vid avresan, och statusen talar om att det hände.
4. Sänkningen går aldrig under en fast frysskyddsgräns.

Skulle två påslagna planers tidsfönster krocka avgör ordningen i listan
vilken som gäller — TrueTemp varnar och vägrar spara ändringen om det
skulle hända, så att det aldrig sker i tysthet. Kortet visar också vilken
plan (om någon) som är aktiv just nu.

---

## Bytt givare?

TrueTemp lär sig av avläsningarna från dina ute- och innegivare. Byter du en
givare mot en ny, flyttar den eller får en som visar märkbart annorlunda,
stämmer det den lärt sig av den gamla inte längre. Den rättar sig själv med
tiden, men det kan ta veckor för utetemperaturer som sällan förekommer. För
en ren start:

1. Gå till **Utvecklarverktyg → Åtgärder**.
2. Välj **TrueTemp: Nollställ inlärd data** och välj din zon.
3. Kör den.

TrueTemp glömmer det den lärt sig och börjar om från det försiktiga
startläget, utan omstart. Dina inställningar och scheman behålls. Det går
inte att ångra, och det finns medvetet ingen knapp för det, så att det inte
går att trycka på av misstag. Visar den nya givaren inom ungefär en halv
grad samma värde som den gamla kan du hoppa över det här.

Du kan också nollställa bara det TrueTemp lärt sig för den aktuella
utetemperaturen, i stället för att börja om helt. Det som lärts in för andra
utetemperaturer behålls.

---

## Vill du ha den tekniska bakgrunden?

Texten ovan är hela historien för de allra flesta. Är du nyfiken på exakt hur
inlärningen fungerar under huven, eller är du utvecklare, finns den
[tekniska dokumentationen](docs/TECHNICAL.md) (på engelska). Byggd med Claude code.

---

## Licens

MIT — se [LICENSE](LICENSE).


<!-- ha-marketplace:exclude-start -->
## Ubuntu development

See [Ubuntu setup and validation](docs/ubuntu.md) for native tools, tests and local packaging.
<!-- ha-marketplace:exclude-end -->
