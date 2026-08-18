# Produkcijski podatki

Od 5. avgusta 2026 naprej mapa `data/` vsebuje produkcijske podatke uporabnika.

- Ne briši, prazni, ponastavljaj ali nadomeščaj produkcijske SQLite baze, emailov, računov, webhook plačil, prilog, nastavitev, dnevnikov, Gmail UID evidence, VAPID ključev ali PWA naročnin.
- Vse spremembe sheme morajo biti migracije, ki ohranijo obstoječe vrstice in so združljive z že ustvarjeno bazo. Ne predpostavljaj prazne baze ali ponovnega uvoza Gmaila.
- Testi in razvojna orodja morajo uporabljati začasno oziroma ločeno testno bazo in ne smejo pisati v `data/`.
- Pred tvegano migracijo najprej naredi preverjeno varnostno kopijo baze in prizadetih prilog. Destruktivna sprememba je dovoljena samo na izrecno, aktualno zahtevo uporabnika z natančno navedenim obsegom.
- Ohrani povezave med emaili, računi, webhook plačili in prilogami ter obstoječe ID-je, ker jih uporabljajo PWA povezave in obvestila.
