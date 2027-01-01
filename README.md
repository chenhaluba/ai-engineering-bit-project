# מערכת תשלומים חכמה: פרויקט גמר

אב־טיפוס לימודי דמוי ביט: שרת MCP, סוכנים ב־LangGraph, מסכי Gradio, מודל הונאה, גרף ידע, שליפת מסמכים ומסלול נתונים אל Superset. כל האנשים, הכסף והכרטיסים מדומים.

## מצב האימות

| חלק | מצב |
|---|---|
| כסף, אישורים, שרת MCP, סוכנים, מסכים, מודל הונאה, שליפת מסמכים | נבדקו ב־PostgreSQL אמיתי. תוצאות: [evidence/test_families.md](evidence/test_families.md) |
| Kafka, Flink, Iceberg/Polaris, MinIO, Doris, Cube, Superset, Ontop | התצורות כתובות ו**לא הורצו**. שלבי אימות: [docs/verify-with-docker.md](docs/verify-with-docker.md) |
| מודל שפה אמיתי (OpenAI) | הקוד קיים ו**לא הורץ**, כי לא הוגדר מפתח |
| `superset/export/dashboards.zip` | ייווצר בהרצת `bitpay dashboards`. עדיין אינו קיים |

## הפעלה בלי Docker

נדרש [uv](https://docs.astral.sh/uv/). ההתקנה נשארת בתוך תיקיית הפרויקט.

```powershell
uv sync
```

```powershell
uv run bitpay download-models
```

```powershell
uv run bitpay demo
```

המסכים נפתחים ב־http://127.0.0.1:48101. הסיסמאות נוצרות אקראית ונשמרות ב־`.secrets/credentials.json`, שאינו נכנס ל־Git. המשתמשים: `C001` עד `C010` לקוחות, `R001` עד `R004` נציגים, `FRAUD1` בודק, `ADMIN1` מנהל.

בלי המודל שב־`download-models` שליפת המסמכים עובדת בחיפוש מילולי בלבד.

## מחברת הכניסה

`final_agentic_payment_project.ipynb` יוצרת מסד זמני, מפעילה את השרת ומדגימה את התהליכים. להרצה מחדש יש לבחור את הסביבה `.venv`.

## פקודות

| פקודה | פעולה |
|---|---|
| `uv run bitpay init` | יצירת `.env` עם סיסמאות מקומיות. קובץ קיים אינו נדרס |
| `uv run bitpay setup` | יצירת טבלאות, טעינת הנתונים פעם אחת וסיסמאות חדשות |
| `uv run bitpay serve` / `ui` | שרת MCP ומסכים, בתהליכים נפרדים |
| `uv run bitpay train-fraud` | אימון המודל והערכתו |
| `uv run bitpay evaluate-rag` | בניית האינדקס מחדש ומדידת השליפה |
| `uv run bitpay evaluate-critique` | מדידת הביקורת העצמית, ועם מפתח גם מול מודל אמיתי |
| `uv run bitpay evidence` | כל הבדיקות, טבלת 32 המשפחות והתרשימים |
| `uv run bitpay lake-up`, `relay`, `lake-check`, `lake-recover`, `dashboards` | מסלול הנתונים. דורש Docker |

בדיקות בלבד: `uv run pytest -q -n 8`.

**מודל שפה:** יש להוסיף `OPENAI_API_KEY` ל־`.env`. בלי מפתח הסוכנים עובדים לפי כללים ונוסח קבוע, והמסך מציין זאת.

**איפוס ההדגמה:** עוצרים אותה ומוחקים את `%TEMP%\bitpay-devdb\demo`. איפוס הסביבה שב־Docker מתואר במדריך האימות.

## מבנה

| תיקייה | תוכן |
|---|---|
| `src/bitpay` | שירותים עסקיים, `tools` (כלי MCP), `agents`, `ui`, `lake`, `sql` |
| `data` | חבילת הנתונים של הקורס ושאלות ההערכה |
| `ontop` | אונטולוגיה, מיפוי ושמונה שאילתות |
| `flink`, `cube`, `superset`, `docker`, `compose.yaml` | מסלול הנתונים |
| `artifacts` | מודל ההונאה, אינדקס המסמכים ותוצאות ההערכה |
| `evidence` | תוצאות בדיקה, תרשימים וצילומי מסך |
| `docs` | [דוח מסכם](docs/report.md), [ארכיטקטורה](docs/architecture.md), [מודל ההונאה](docs/fraud_model_report.md), [מילון נתונים](docs/data_dictionary.md), [אימות ב־Docker](docs/verify-with-docker.md) |
