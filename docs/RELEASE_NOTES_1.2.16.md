# Guardian 1.2.16

V **Nastavení → Rádio → Způsob řízení** přibyla volba **Digirig / FLRig**.

| Rozhraní | Nastavení PTT v Guardianu | Ladění |
| --- | --- | --- |
| Digirig Mobile | RTS na portu CP210x nebo PTT z FLRig | Volitelně FLRig přes odpovídající sériový kabel a konfiguraci Digirigu |
| Digirig Lite | GPIO3 (RA-Board), tón vpravo nebo VOX | Ručně na rádiu |
| Digirig DR-891 | GPIO3, tón vpravo, VOX nebo PTT z FLRig. U FT-891 lze použít i RTS/DTR s odpovídající volbou PC KEYING v rádiu. | Volitelně FLRig přes port Enhanced FT-891 |
| Digirig VOX PTT Cable | Tón vpravo nebo VOX přes kompatibilní stereofonní zvukový výstup | Ručně na rádiu |

Vyberte odpovídající zvukový vstup a stereofonní výstup. Pro GPIO3 vyberte zařízení USB C-Media a použijte **Obnovit USB**, pokud bylo rozhraní připojeno dodatečně. Na Linuxu potřebuje uživatelský účet přístup k sériovému portu a pro GPIO3 také k příslušnému zařízení `hidraw`.

Pro CAT spusťte [FLRig](https://www.w1hkj.org/flrig-help/) a v něm nastavte model rádia, port a klíčování. V Guardianu zapněte čtení a ladění přes FLRig. Výchozí adresa je `127.0.0.1` a port `12345`. Když stejné COM zařízení slouží pro CAT i RTS, nastavte RTS v aplikaci FLRig a v Guardianu vyberte **PTT z FLRig**, aby port otevíral jediný proces. Pro samostatný klíčovací port nebo GPIO3 lze PTT ovládat přímo v Guardianu a ponechat ladění na FLRig.

Řídicí rámce a nativní modemy Guardianu vysílají data vlevo. Při tónovém PTT hraje vpravo klíčovací tón a v režimu VOX se vysílací zvuk posílá do obou kanálů. Externí VARA si zvukový výstup řídí sám. Se sériovým, GPIO3 nebo FLRig PTT ponechte klíčování VARA na Guardianu. Pro zvukové PTT musí zvuk z VARA dorazit i na pravý kanál, případně použijte GPIO3 u modelů, které ho mají.

Před prvním spojením zkontrolujte **Test PTT**, návrat do příjmu a skutečnou frekvenci rádia. Informace o hardwarových revizích a zapojení jsou v [přehledu výrobce](https://digirig.net/choosing-digirig-model/).
