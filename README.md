# Merge train playground

Malý testovací projekt v Kotlinu (Gradle, JDK 21) pro vyzkoušení merge vlaku (`.github/merge-train/README.md`).

- `src/main/kotlin/playground/`: dvě jednoduché funkce (`Calc`, `greet`)
- `src/test/kotlin/playground/`: testy (kotlin.test + JUnit 5)
- lint: ktlint (`./gradlew ktlintCheck`, opravy přes `./gradlew ktlintFormat`)
- `.github/workflows/ci.yml`: PR pipeline lint → build → test, uměle natažená na ~6–7 min

Lokálně: `./gradlew ktlintCheck assemble test`

## Rozjetí

1. Nahrát obsah do prázdného repa a nastavit `dev` jako **výchozí větev**.
2. Nastavit GitHub App, repo a ruleset podle `.github/merge-train/README.md`. Required checks: `lint`, `build`, `test`.
3. Založit pár PR do `dev` a přidat jim label `merge-train`.

## Scénáře k vyzkoušení

| Scénář | Jak ho vyvolat | Očekávání |
|---|---|---|
| Běžný průchod | 3 PR, každé mění jiný soubor | Mergují se po jednom. Každé se rebasne až ve chvíli, kdy je na řadě. |
| Padající test | V `Calc.kt` změnit `a + b` na `a - b` | `failed` + komentář s odkazem na `test`. Vlak pokračuje dalším PR. |
| Padající lint | Do `Greet.kt` přidat `import java.util.*` | Vypadne už po lintu, build a test se nespustí. |
| Padající build | Do `Greet.kt` přidat nesmysl, např. `val x: Int = "a"` | Vypadne na `build`. |
| Konflikt | 2 PR přidají jiný řádek na konec `CHANGELOG.md` | Druhé PR vypadne s výpisem konfliktního souboru. |
| Push během vlaku | Pushnout do PR, které je `in progress` | Pipeline se pustí znovu, PR zůstane ve vlaku. |
| Hotfix mimo vlak | Push přímo do `dev` (nebo ruční merge) | `in progress` PR se rebasne znovu a pipeline se restartuje. |
| Znovuzařazení | PR s `failed` opravit a přidat `merge-train` | `failed` zmizí, starý komentář se skryje, PR jde na konec fronty. |
| Vyřazení | Odebrat label PR, které je `in progress` | Auto-merge se vypne, na řadu přijde další PR. |
| Chybějící approve | Přidat label na PR bez approve (pokud ruleset approve vyžaduje) | Hned `failed`, pipeline se nespouští. |

Pro rychlejší pokusy nastav repo variables `LINT_DELAY`, `BUILD_DELAY` a `TEST_DELAY` (v sekundách), např. na `10`.
