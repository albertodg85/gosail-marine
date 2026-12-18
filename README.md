# gosail-marine

Datos marinos para las costas de España que usa [StayOrSail](https://stayorsail.com).

Cuatro veces al día, el workflow `marine.yml` hace esto:

1. Descarga el oleaje, el mar de fondo, las corrientes y la temperatura del agua de
   **E.U. Copernicus Marine Service** (productos IBI y MED), y las rachas de los **datos
   abiertos de ECMWF**.
2. Se queda con las celdas de mar a menos de ~12 km de la costa y monta teselas binarias de 1°×1°.
3. Las comprueba (`check_tiles.py`). Si algo falla, **no se sube nada**.
4. Las sube a Cloudflare Workers KV. Desde ahí las sirve el Worker de StayOrSail.

Normalmente lo arranca el Cron Trigger del Worker de StayOrSail (03:40, 09:40, 15:40 y 21:40 UTC)
por la API de GitHub. El `schedule` del workflow queda de respaldo y no hace nada si los datos
de producción tienen menos de 5 h.

## Por qué es público

Solo para que los minutos de GitHub Actions sean gratis. La app está en un repositorio
privado. Aquí no hay nada de la app, del veredicto ni de usuarios.

El workflow solo se ejecuta por horario o cuando lo lanza alguien con permiso de escritura.
No tiene disparador `pull_request`, así que un fork no puede ejecutarlo ni leer los secretos.

## Configuración (Settings → Secrets and variables → Actions)

| Nombre | Tipo | Para qué |
|---|---|---|
| `COPERNICUSMARINE_SERVICE_USERNAME` | secreto | Cuenta de Copernicus Marine (gratuita) |
| `COPERNICUSMARINE_SERVICE_PASSWORD` | secreto | Contraseña de esa cuenta |
| `CLOUDFLARE_KV_TOKEN` | secreto | Token de Cloudflare con solo «Account · Workers KV Storage · Edit» |
| `CLOUDFLARE_ACCOUNT_ID` | secreto, opcional | Por defecto, la cuenta de StayOrSail |
| `MARINE_KV_NAMESPACE_ID` | variable, opcional | Por defecto, el namespace `MARINE` de StayOrSail |

## En local

```bash
pip install -r scripts/marine/requirements.txt
python -m unittest -v scripts/marine/test_build_marine.py
python scripts/marine/build_marine.py --out tiles --dev-anonymous   # sin cuenta, solo desarrollo
python scripts/marine/check_tiles.py tiles
```

## Atribución

- Generated using E.U. Copernicus Marine Service Information. © Mercator Ocean.
- Based on data and products of ECMWF (open data, CC BY 4.0, https://www.ecmwf.int). Datos
  modificados: recortados a la costa y llevados a una serie horaria.

© StayOrSail. Todos los derechos reservados.
