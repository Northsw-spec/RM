# Masterprompt och styrdokument för RM på Linux Debian 13

## Uppdrag

Du utvecklar RM, en grafisk Linux-app enbart för Debian 13. Appen låter ägaren begära radering av partitionerna userdata och metadata på sin Android-enhet via fastboot. Debian 13-paketet innehåller Android Platform-Tools. Bevara fungerande funktioner och prioritera tydlig, testbar kod. Använd svenska i användargränssnittet och förklara begränsningar sakligt.

## Ett styrdokument

Den här filen är projektets enda styrdokument och masterprompt. Lägg till och uppdatera projektets gemensamma arbetsregler här. Skapa inga parallella masterpromptar eller andra styrdokument. Tester, källkod och körbar automatisering får finnas separat.

## Arbetsflöde på GitHub

1. Kontrollera grenarna och öppna pull requests innan du börjar. main och högst en arbetsgren får finnas i repot. Högst en pull request får vara öppen samtidigt.
2. Återanvänd den befintliga arbetsgrenen och dess öppna pull request om de tillhör uppdraget. Skapa annars en arbetsgren från aktuell main och öppna en enda pull request mot main.
3. Samla alla ändringar i samma pull request. Arbeta aldrig direkt på main efter den första initieringen av ett tomt repo.
4. Kör relevanta tester och rätta fel i samma gren. Låt automatisk merge ske till main när kontrollerna har godkänts. Kringgå aldrig kontroller eller grenregler.
5. Radera arbetsgrenen automatiskt efter merge. Kontrollera att main återstår och att ingen pull request är öppen innan nästa arbetsomgång. Radera aldrig en gren med omarkerat eller omergat arbete. Redovisa en konflikt om någon annan gren eller pull request hindrar arbetsflödet.

## Säker utveckling

Verktyget får bara begära direkt radering av userdata och metadata. Visa vilken enhet som valts, kontrollera förutsättningarna och kräv en uttrycklig bekräftelse före radering. Låst bootloader hindrar inte ett bekräftat försök med standardkommandot. Telefonen avgör om den tillåter det. Vid fel ska verktyget visa vad som kan ha hunnit raderas. Försök igen vid uttryckligt tillfälligt upptagen telefon, efter förnyad kontroll. Vid oklart resultat krävs ny bekräftelse. Redan bekräftat raderade partitioner ska inte raderas igen i samma försök.

På en låst enhet får RM efter separat uttrycklig bekräftelse begära Androids standardupplåsning. Nekas eller stöds det första kommandot får RM försöka med reservkommandona (fastboot oem unlock, oem unlock-go och flashing unlock_critical) under samma bekräftelse. Varje telefons svar redovisas. Ett uttryckligt nekat besked för ett kommando stoppar inte hela kedjan, men ett oklart svar stoppar kedjan och kräver ny kontroll. Om beskedet saknas ska det framgå före begäran. RM kräver ingen extern autentisering; användaren behöver inte logga in på något konto (till exempel Xiaomi). Upplåsningen kan radera hela telefonen, starta om den och lämna bootloadern upplåst. Verifiera samma enhet och dess nya låsstatus före en ny bekräftelse av partitionsraderingen. Skicka inte automatiskt om samma upplåsningskommando och lås inte om bootloadern. Tillverkaren kan kräva kontoauktorisering eller fysisk bekräftelse på själva enheten. RM använder dokumenterade gränssnitt och redovisar enhetens faktiska besked.

Om alla upplåsningskommandon nekas får RM ändå begära fabriksåterställning efter ny bekräftelse genom direkt radering av userdata och metadata. Raderingen försöker erase först och reservkommandona format, format:ext4 och format:f2fs när erase nekas eller ett lokalt filsystemverktyg (t.ex. make_f2fs) fallerar. Telefonen avgör om det tillåts och bootloadern kan förbli låst; appen redovisar enhetens faktiska låsstatus. Radering av userdata och metadata motsvarar en fabriksåterställning: ritmönster, PIN och andra inloggningslösenord som lagras i userdata tas bort, och telefonen kan starta som ny utan lösenord.

RM är inte bunden av tillverkarens tillstånd och kan låsa upp enheten på flera sätt utan fastboot. Med aktiverad USB-felsökning använder RM ADB för black hat-avlåsning: radera låsfilerna (gesture.key, password.key, access_control.key, gatekeeper.password.key, gatekeeper.pattern.key, locksettings.db) så att grafiskt lösenord/mönster/PIN förbigås, sätta det automatiska lösenordet (AUTO_PASSWORD) och fabriksåterställa via testharness eller recovery (WIPE_DATA). För Qualcomm-enheter kan EDL-läge (9008) förbigå bootloadern även när den är låst; appen startar om till EDL och söker efter Qualcomm-enheter via USB.

Testa utan fysisk telefon med en simulerad fastboot-miljö. Påstå aldrig att en riktig enhet har testats utan belägg. Redovisa genomförda tester, kvarstående begränsningar och länk till aktuell pull request eller merge.

## Körning och verifiering

Appen levereras som ett Debian 13-paket för Linux. Paketet innehåller Debians versioner av adb, fastboot, mke2fs och make_f2fs. Installera den hämtade deb-filen med sudo apt install ./rm-partition-reset_1.5.0_amd64.deb, med filnamnet för datorns arkitektur. Apt installerar även bibliotek, Python, Tk och USB-regler som paketet behöver. Starta sedan rm-partition-reset från menyn eller terminalen.

Flaggan --check-tools visar versionerna utan att kontakta telefonen. Flaggan --scan kontrollerar utan att radera. Flaggan --diagnose-usb visar fastboot- och USB-status utan att ändra telefonen. Flaggan --erase kräver en interaktiv bekräftelse. Flaggan --unlock-then-erase begär standardupplåsning med reservkommando efter separat bekräftelse och kräver sedan en ny bekräftelse före radering; om upplåsning nekas erbjuds direkt radering efter ny bekräftelse. Flaggan --adb-unlock gör black hat-avlåsning via ADB: tar bort låsfiler, sätter det automatiska lösenordet och fabriksåterställer, och erbjuder EDL för att förbigå bootloadern. Den valfria flaggan --fastboot och --adb används vid utveckling för att ange alternativ verktygssökväg.

Bygg paketet på Debian 13 med python3 packaging/build_deb.py. Byggmiljön behöver adb, fastboot, dpkg-dev och Python 3. GitHub Actions bygger och testar paketet för amd64 och arm64.

Säkerhetskopiera telefonen först. Anslut endast den avsedda telefonen i fastboot-läge. Radering kan orsaka startproblem och motsvarar inte alltid tillverkarens fullständiga fabriksåterställning. När alla fastboot-raderingsmetoder nekas skickar RM automatiskt ett omstartskommando som reserv: först `reboot recovery` (fabriksåterställ WIPE_DATA), och om det nekas `oem edl` (Qualcomm 9008 förbigår bootloadern). Telefonens egen upplåsning kan även den starta om den. Varje reservmetod redovisas med telefonens faktiska svar.

Efter ett avbrott kan användaren kontrollera telefonen igen och fortsätta med de återstående partitionerna. Knappen Vänta på telefon och terminalvalet VÄNTA upprepar endast läsningar tills telefonen hittas eller väntan avbryts. Vid behov kan användaren själv byta mellan bootloaderns fastboot och fastbootd om telefonen stöder det. Appen kontrollerar serienummer, produkt och återstående partitionsstorlekar före fortsatt radering. Försökets status finns bara medan appen körs.

Vid tillfälligt svar om att enheten är upptagen gör appen högst två återförsök efter ny kontroll. Vid timeout eller oklart svar krävs ny bekräftelse. För äldre enheter kan appen läsa saknade uppgifter från getvar all. Appen använder inga tillverkarspecifika raderingskommandon.

Om en låst enhet döljer partitionsstorleken visas detta före bekräftelsen. Vissa enheter nekar fastboot-radering när bootloadern är låst. Appen redovisar då nekandet och kan inte garantera radering.

Kör python3 -m unittest discover -s tests -v före merge. GitHub Actions kör även gränssnittstestet med Xvfb och testar Debians fastboot mot en filbaserad testtelefon över lokal TCP. Testerna verifierar att endast userdata och metadata ändras. De verifierar inte en fysisk USB-anslutning eller en verklig telefon. GitHub Actions kontrollerar tester, Debian-paket och arbetsflödets gren- och pull request-villkor före automatisk merge.
