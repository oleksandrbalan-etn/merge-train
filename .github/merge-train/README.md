# 🚂 Merge train

PR se do cílové větve mergují **po jednom**, vždy **merge commitem** a vždy **rebasnuté na aktuální tip** cílové větve. Historie je tak semi-lineární. Pipeline běží přímo na PR, takže výsledky jsou vidět tam, kde je dev čeká. Další PR ve frontě se nerebasuje a nespouští se mu nic, dokud předchozí nedojede.

## Jak to používat

| Label | Význam |
|---|---|
| `merge-train` | Přidává dev, když má PR approvy a vyřešené diskuze. PR čeká ve frontě. |
| `merge-train: in progress` | PR je na řadě: bot ho rebasnul, běží pipeline a je zapnutý auto-merge. Na každou cílovou větev je v tomto stavu nejvýš jedno PR. |
| `merge-train: failed` | PR vypadlo z vlaku. Důvod je v komentáři od bota. |

- **Pořadí:** podle času posledního přidání labelu `merge-train` (FIFO).
- **Znovu zařadit po selhání:** stačí přidat `merge-train`. Bot sám odebere `failed` a staré komentáře skryje jako outdated. PR jde na konec fronty.
- **Vyřadit z vlaku:** odebrat label. Bot vypne auto-merge, který sám zapnul.
- **Push do PR, které je `in progress`:** pipeline se pustí znovu. Pokud push PR „odrebasoval“ (je za cílovou větví nebo obsahuje merge commit), bot ho rebasne znovu.
- **Cílová větev se pohne mimo vlak** (hotfix): PR v `in progress` se rebasne znovu a pipeline se restartuje.

PR vypadne z vlaku (`failed` + komentář), když:

- selže pipeline (komentář obsahuje odkazy na spadlé checky),
- rebase skončí konfliktem (komentář vypíše konfliktní soubory),
- PR nemá approvy, má nevyřešené diskuze, je draft nebo je z forku,
- PR je `in progress` déle než `MERGE_TRAIN_TIMEOUT_MINUTES` (výchozí 120 min),
- cílová větev nemá ruleset s „Require branches to be up to date“.

## Pro které větve vlak jede

**Automaticky pro každou cílovou větev, jejíž ruleset má required status checks se zapnutým „Require branches to be up to date before merging“.** Chceš vlak pro novou feature větev? Stačí přidat větev do cíle rulesetu (např. `feature/**`). Každá cílová větev má vlastní nezávislou frontu.

## Nastavení (jednorázově)

### 1. GitHub App

Settings organizace → Developer settings → GitHub Apps → New. Webhook není potřeba (vypnout).

Repository permissions:

| Permission | Přístup | Proč |
|---|---|---|
| Contents | Read & write | push rebasnutých PR větví, merge |
| Pull requests | Read & write | auto-merge, merge |
| Issues | Read & write | labely, komentáře |
| Workflows | Read & write | rebase PR, které mění `.github/workflows/*` |
| Checks, Commit statuses | Read | výsledky pipeline |
| Metadata | Read | povinné |

Pak:

- Appku nainstaluj na repo.
- Do repa (nebo organizace) přidej **variable** `MERGE_TRAIN_APP_ID` a **secret** `MERGE_TRAIN_APP_PRIVATE_KEY`.
- Volitelně přidej variable `MERGE_TRAIN_TIMEOUT_MINUTES`.

> Token appky je nutný: push a merge přes `GITHUB_TOKEN` by nespustily pipeline ani další workflow.

### 2. Nastavení repa (Settings → General → Pull Requests)

- ✅ Allow merge commits. Squash a rebase merge vypnout.
- ✅ Allow auto-merge.

### 3. Ruleset na cílové větve (`dev`, `release/**`, případně `feature/**`)

- **Require a pull request before merging.** Allowed merge methods: jen **Merge**.
  - Required approvals: podle vás.
  - **Dismiss stale approvals when new commits are pushed:** ověřit na testovacím PR, jestli rebase od bota approve nezruší. Pokud ano, vypnout, jinak PR po rebase vypadne s „nemá approvy“.
  - **Require approval of the most recent reviewable push:** vypnout. Posledním pusherem je bot, takže by bylo potřeba approve po každém rebase.
  - Require conversation resolution: doporučeno.
- **Require status checks to pass.** Zaškrtnout **Require branches to be up to date before merging** (tímhle se vlak pro větev zapíná) a vybrat required checky (build, test, lint).
- **Require signed commits:** vypnout. Bot při rebase vytváří nové, nepodepsané commity.
- Bypass pro appku **není potřeba**. Bot pushuje jen do PR větví a merguje přes PR.

### 4. CI workflow

- Musí běžet na `pull_request` (včetně `synchronize`) pro všechny cílové větve s vlakem.
- Jeho `name:` musí být uvedený v `merge-train.yml` v `on.workflow_run.workflows` (výchozí `CI`).
- Doporučené nastavení, aby se staré běhy po rebase rušily a neplýtvaly runnery:

  ```yaml
  concurrency:
    group: ci-${{ github.event.pull_request.number || github.ref }}
    cancel-in-progress: true
  ```

- Tip: lint a rychlé testy dej na začátek a ostatní joby přes `needs:` až po nich. Při chybě pak PR vypadne za pár minut místo za 40.

### 5. Soubory

```
.github/workflows/merge-train.yml   # koordinátor (spouštění, filtrování eventů)
.github/merge-train/reconcile.py    # logika vlaku (Python 3, jen standardní knihovna)
.github/merge-train/README.md       # tenhle návod
```

Workflow musí být na výchozí větvi. `workflow_run` a `schedule` běží vždy z ní. Skript se z bezpečnostních důvodů vždy bere z výchozí větve, nikdy z PR.

## Jak to funguje uvnitř

Koordinátor nemá vlastní stav a nikdy nečeká na pipeline. Spustí se na změnu labelu, push do `in progress` PR, dokončení CI, merge, push do `dev`/`release/**` a cronem každých 15 min. Pokaždé přečte stav repa a pro každou cílovou větev udělá další krok:

1. Uklidí labely na zavřených PR. U znovu zařazených PR odebere `failed` a skryje staré komentáře.
2. Pokud žádné PR není `in progress`, vezme nejstarší z fronty.
3. Zkontroluje PR, které je na řadě: fork, draft, approvy, diskuze, timeout.
4. Pokud PR není na tipu cílové větve (nebo obsahuje merge commity), rebasne ho, pushne `--force-with-lease`, zapne auto-merge (metoda Merge) a skončí. Pipeline se spustí sama.
5. Pokud pipeline selhala, nastaví `failed` + komentář a pokračuje dalším PR z fronty.
6. Jinak zajistí auto-merge. Pokud je PR už zelené, zmerguje ho rovnou a pokračuje dalším.

Ruleset s „up to date“ je zároveň pojistka: GitHub nezmerguje nic, co není rebasnuté na aktuální tip, ani kdyby bot udělal chybu.

## Známá omezení

- **PR z forků nejsou podporované:** appka do nich nemůže pushnout.
- **Selhání i nepovinného checku** (např. coverage) PR z vlaku vyřadí. Bot hodnotí souhrnný stav všech checků na commitu.
- **Pouze rulesety:** detekce zapnutých větví čte jen rulesety, ne starší „branch protection rules“.
- **Zpoždění po hotfixu:** pokud se pohne cílová větev mimo `dev`/`release/**` (např. hotfix do feature větve), vlak si toho všimne až při cronu (≤ 15 min).
- **Kapacita:** při pipeline 30–40 min projde ~1,5–2 PR za hodinu na jednu cílovou větev. PR, které už sedí na tipu se zeleným CI, projde bez dalšího běhu.

## Otevřené body

### Ruční merge mimo vlak

**Stav:** dev může PR, které je zelené a rebasnuté na aktuální tip, zmergovat ručně tlačítkem Merge a předběhnout frontu. Semi-lineární historie zůstane zachovaná, protože ji hlídá ruleset s „up to date“. Posune se ale cílová větev, takže PR, které je zrovna `in progress`, se musí rebasnout znovu a jeho pipeline běží zbytečně podruhé.

**Varianta A (doporučená): required check `merge-train` nastavovaný jen botem**

- Bot nastaví commit status `merge-train` na success jen PR, které je `in progress`, a to na jeho aktuální head (po každém rebase i po pushi autora znovu).
- V rulesetu se `merge-train` přidá mezi required checks a jako zdroj se vybere jen GitHub App vlaku. Nikdo jiný ho nastavit nemůže.
- PR ve frontě nebo mimo vlak ručně zmergovat nejde. PR, které je na řadě, ručně zmergovat jde, ale to nevadí, protože je stejně první.
- Hotfixy: tým release managerů do bypass listu rulesetu.
- Vyžaduje: úpravu `reconcile.py` a oprávnění appky **Commit statuses: write**.

**Varianta B: „Restrict updates“ s bypassem jen pro appku**

- Mergovat do cílové větve smí jen bot.
- Musí to být **samostatný ruleset**. Bypass v hlavním rulesetu by appce dovolil obejít i required checks a auto-merge by zmergoval PR hned, bez pipeline.
- Křehčí na nastavení a hůř se ladí.

**K rozhodnutí s týmem:**

1. Zakázat ruční merge vůbec?
2. Pokud ano, varianta A, nebo B?
3. Kdo smí dělat hotfixy mimo vlak?
