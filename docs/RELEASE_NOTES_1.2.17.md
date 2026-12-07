# Guardian 1.2.17

Vlastní značku i adresu protistanice lze zadat jako `OK1ABC`, `OK1ABC/M`, `OK1ABC/P` nebo s jednou až dvěma číslicemi za pomlčkou, například `OK1ABC-3`, `OK1ABC-10` či `OK1ABC-99`. Platí dosavadní limit 16 znaků. Malá písmena se převedou na velká.

Guardian zachovává celou značku v poště, trasách, hledání stanice i potvrzeních doručení. Například zpráva pro `OK1ABC/P` patří právě této stanici. Nastavení Digirigu z verze 1.2.16 zůstává součástí programu.

VARA a ARDOP používají ve vlastním spojení základní značku, případně s podporovaným číselným SSID 1–15. U `/M`, `/P` a dalších číselných přípon sestaví modemové spojení základní značka, zatímco řídicí rámce a pošta Guardianu přenášejí přesnou variantu. Pro souběžný provoz více variant stejné základní značky na jednom kanálu použijte SC‑FTN, který modemovou adresu nesdílí. Pro plnou podporu nových variant používejte 1.2.17 na obou stanicích.

Volitelný internetový přenos ARDOS CZ vyžaduje, aby server příslušnou variantu značky podporoval a měl ji registrovanou.
