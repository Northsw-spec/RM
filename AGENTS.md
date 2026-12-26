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

Verktyget får bara begära radering av userdata och metadata. Visa vilken enhet som valts, kontrollera förutsättningarna och kräv en uttrycklig bekräftelse före radering. Utför inga upplåsningar, omstarter eller andra ändringar automatiskt. Vid fel ska verktyget avbryta och visa vad som kan ha hunnit raderas.

Testa utan fysisk telefon med en simulerad fastboot-miljö. Påstå aldrig att en riktig enhet har testats utan belägg. Redovisa genomförda tester, kvarstående begränsningar och länk till aktuell pull request eller merge.

## Körning och verifiering

Appen kräver Python 3.10 eller senare och Android SDK Platform-Tools. Starta redmi_partition_reset.py med Python för det grafiska gränssnittet. Flaggan --scan kontrollerar utan att radera. Flaggan --erase kräver en interaktiv bekräftelse. Ange vid behov sökvägen till fastboot med --fastboot.

Säkerhetskopiera telefonen först. Anslut endast den avsedda telefonen i fastboot-läge. Radering kan orsaka startproblem och motsvarar inte alltid tillverkarens fullständiga fabriksåterställning. Appen låser inte upp bootloadern och startar inte om telefonen.

Kör python3 -m unittest discover -s tests -v före merge. GitHub Actions kontrollerar tester och arbetsflödets gren- och pull request-villkor före automatisk merge.
