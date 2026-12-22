# Guardian 1.3.0

## Dvě pracovní prostředí

Při prvním spuštění si vyberte **Dispečink** nebo **Klasické**. Volba platí pro další spuštění. Změnit ji můžete v **Nastavení stanice → Vzhled → Rozhraní**. Obě prostředí pracují se stejnou poštou, stanicemi a konfigurací. Přepnutí nevyžaduje restart. K dispozici je čeština i angličtina a světlý, tmavý nebo systémový motiv.

- Dispečink se otevře v poště. Přepínač **Tabulka** zobrazí všechny sloupce a řazení. Dvojklik otevře zprávu v samostatném okně.
- **Uložit koncept** zachová přílohy, prioritu a výsledný text. U šablon se znovu otevírá sestavený text. **Upravit koncept** umožní doplnit adresáta a zařadit zprávu do fronty.
- Na stránce **Provoz** lze otevřít poslední zprávy, fronty i přehled připravenosti. **Síť → Schéma** zobrazuje výběr tras, jejich zdroj a další skok. Stanici lze vybrat v grafu nebo v seznamu a otevřít pro ni novou zprávu. Schéma neudává vzdálenosti ani nepotvrzuje průchodnost trasy.
- Horní karty ukazují stav rádií a další krok připojení. Pod **Ovládání rádií** najdete podrobné ovládání, údaje a statistiky. Nabídka **☰** obsahuje i původní nástroje, diagnostiku a nápovědu.
- **Provoz** zobrazuje spektrum a vodopád ze vstupu aktivního řídicího kanálu. Vybírat lze mezi R1 a R2. Přepnutí uvolní předchozí monitor. Pozastavení grafu nepozastavuje příjem ani nahrávání. Samostatné okno spektra zůstává dostupné přes **Ctrl+Shift+W**, pokud ho vybraný modem podporuje.
- **F11** zapíná i vypíná celou obrazovku. V užším okně otevřete boční panel tlačítkem **Aktivita**. Na nízké obrazovce je možné posunout obsah svisle.

## AIOC a SC-FTN

U rozpoznaného AIOC začíná SC-FTN bez nového ověřeného měření nejvýše na **6,3 % digitální amplitudy TX**. Nižší hodnota z profilu se zachová. Rozpoznání využívá název zvukového výstupu obsahující AIOC nebo volbu PTT AIOC u VOX, Guardian K5 či K61. Pokud se kabel hlásí jen jako USB Audio Device a používáte jiné PTT, zapněte **Nastavení stanice → Zvuk → Používám AIOC s obecným názvem USB**. Volba je pro každé rádio samostatná. Režim PTT vybírejte podle skutečného zapojení.

**Auto Tune vyžaduje na obou stranách Guardian 1.3.0 s kalibračním protokolem v6.** Formát běžných přenosů zpráv se nemění. Dosavadní kalibrace AIOC zůstávají uložené odděleně. Po aktualizaci zopakujte měření.

1. Na obou stanicích zvolte SC-FTN, odpovídající šířku, správný zvukový vstup i výstup a ověřte spojení řídicím kanálem.
2. Kterákoli strana může v Auto Tune zadat značku protistanice a vyslat žádost. Po souhlasu začne obousměrné měření s klíčováním rádia. Rychlá kalibrace zkouší 15 úrovní od 0,1 % do 180 % ve dvou opakováních na každé úrovni. Používá parametry produkčního modemu AUTO včetně geometrie 2K7.
3. Přijímač potvrdí jen dvojici úspěšných dekódování na téže úrovni bez detekovaného ořezu. Při chybějícím potvrzení se nová úroveň pro daný směr neuloží. Výsledek platí pro příslušnou vysílací cestu a šířku.
4. Při varování o přebuzení RX zkontrolujte výstup přijímače a zisk vstupu zvukové karty. Rychlá kalibrace upravuje digitální amplitudu SC-FTN. Hlasitost ve Windows a úrovně řídicího modemu zůstávají beze změny. Analogové zkreslení může nastat i pod digitálním maximem.

## Rozsah ověření

Základem je vydání v1.2.17. Pro Windows x64 je k dispozici instalátor a archiv ZIP, pro Linux x64 archiv tar.gz. Instalátor pro Windows není digitálně podepsaný.

Automatické zkoušky zahrnují obě prostředí Qt, digitální smyčku SC-FTN se šumem a přebuzením, srovnání s G2 2.4.8 a lokální LAB. Před nasazením v terénu zbývá ověřit konkrétní dvojici stanic s AIOC a skutečné úrovně zvukové cesty.
