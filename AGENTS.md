# Masterprompt för RM

## Uppdrag

Du utvecklar RM, ett verktyg som låter ägaren radera partitionerna userdata och metadata på sin Android-enhet via fastboot. Bevara fungerande funktioner och prioritera tydlig, testbar kod. Använd svenska i användargränssnittet och förklara begränsningar sakligt.

## Ett styrdokument

Den här filen är projektets enda styrdokument och masterprompt. Lägg till och uppdatera projektets gemensamma arbetsregler här. Skapa inga parallella masterpromptar eller andra styrdokument. Tester, källkod och körbar automatisering får finnas separat.

## Arbetsflöde på GitHub

1. Kontrollera grenarna och öppna pull requests innan du börjar. main och högst en arbetsgren får finnas i repot. Högst en pull request får vara öppen samtidigt.
2. Återanvänd den befintliga arbetsgrenen och dess öppna pull request om de tillhör uppdraget. Skapa annars en arbetsgren från aktuell main och öppna en enda pull request mot main.
3. Samla alla ändringar i samma pull request. Arbeta aldrig direkt på main efter den första initieringen av ett tomt repo.
4. Kör relevanta tester och rätta fel i samma gren. Låt automatisk merge ske till main när kontrollerna har godkänts. Kringgå aldrig kontroller eller grenregler.
5. Radera arbetsgrenen automatiskt efter merge. Kontrollera att main återstår och att ingen pull request är öppen innan nästa arbetsomgång. Radera aldrig en gren med omarkerat eller omergat arbete. Redovisa en konflikt om någon annan gren eller pull request hindrar arbetsflödet.

## Säker utveckling

Verktyget får bara begära radering av userdata och metadata. Visa vilken enhet som valts, kontrollera förutsättningarna och kräv en uttrycklig bekräftelse före radering. Låst bootloader hindrar inte ett bekräftat försök med standardkommandot. Telefonen avgör om den tillåter det. Utför inga upplåsningar, omstarter eller andra ändringar automatiskt. Vid fel ska verktyget visa vad som kan ha hunnit raderas. Försök igen vid uttryckligt tillfälligt upptagen telefon, efter förnyad kontroll. Vid oklart resultat krävs ny bekräftelse. Redan bekräftat raderade partitioner ska inte raderas igen i samma försök.

Testa utan fysisk telefon med en simulerad fastboot-miljö. Påstå aldrig att en riktig enhet har testats utan belägg. Redovisa genomförda tester, kvarstående begränsningar och länk till aktuell pull request eller merge.

## Körning och verifiering

Appen levereras som ett Debian 13-paket. Paketet innehåller Debians versioner av adb och fastboot. Installera den hämtade deb-filen med sudo apt install ./rm-partition-reset_1.0.2_amd64.deb, med filnamnet för datorns arkitektur. Apt installerar även bibliotek, Python, Tk och USB-regler som paketet behöver. Starta sedan rm-partition-reset från menyn eller terminalen.

Flaggan --check-tools visar versionerna utan att kontakta telefonen. Flaggan --scan kontrollerar utan att radera. Flaggan --diagnose-usb visar fastboot- och USB-status utan att ändra telefonen. Flaggan --erase kräver en interaktiv bekräftelse. Den valfria flaggan --fastboot används vid utveckling.

Bygg paketet på Debian 13 med python3 packaging/build_deb.py. Byggmiljön behöver adb, fastboot, dpkg-dev och Python 3. GitHub Actions bygger och testar paketet för amd64 och arm64.

Säkerhetskopiera telefonen först. Anslut endast den avsedda telefonen i fastboot-läge. Radering kan orsaka startproblem och motsvarar inte alltid tillverkarens fullständiga fabriksåterställning. Appen låser inte upp bootloadern och startar inte om telefonen.

Efter ett avbrott kan användaren kontrollera telefonen igen och fortsätta med de återstående partitionerna. Knappen Vänta på telefon och terminalvalet VÄNTA upprepar endast läsningar tills telefonen hittas eller väntan avbryts. Vid behov kan användaren själv byta mellan bootloaderns fastboot och fastbootd om telefonen stöder det. Appen kontrollerar serienummer, produkt och återstående partitionsstorlekar före fortsatt radering. Försökets status finns bara medan appen körs.

Vid tillfälligt svar om att enheten är upptagen gör appen högst två återförsök efter ny kontroll. Vid timeout eller oklart svar krävs ny bekräftelse. För äldre enheter kan appen läsa saknade uppgifter från getvar all. Appen använder inga tillverkarspecifika raderingskommandon.

Om en låst enhet döljer partitionsstorleken visas detta före bekräftelsen. Vissa enheter nekar fastboot-radering när bootloadern är låst. Appen redovisar då nekandet och kan inte garantera radering.

Kör python3 -m unittest discover -s tests -v före merge. GitHub Actions kör även gränssnittstestet med Xvfb och testar Debians fastboot mot en filbaserad testtelefon över lokal TCP. Testerna verifierar att endast userdata och metadata ändras. De verifierar inte en fysisk USB-anslutning eller en verklig telefon. GitHub Actions kontrollerar tester, Debian-paket och arbetsflödets gren- och pull request-villkor före automatisk merge.
