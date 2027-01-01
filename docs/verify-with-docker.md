# אימות מאוחר: כל מה שדורש Docker

הרכיבים כאן **נכתבו ולא הורצו** במאגר הזה. שום תוצאה בדוח אינה מסתמכת עליהם. אחרי הרצת השלבים יש לעדכן את הטבלה שבסוף.

דרישות: Docker Desktop פועל, כ־13 GB זיכרון פנוי ל־Docker, וכ־20 GB דיסק לבנייה הראשונה. כל הפורטים נפתחים רק ב־127.0.0.1.

## סדר ההרצה

הרצת כל פקודה מתיקיית המאגר, אחת אחרי השנייה.

1. הגדרות וסיסמאות מקומיות:

```powershell
uv run bitpay init
```

2. בדיקת התצורה בלי להפעיל דבר:

```powershell
docker compose config --quiet
```

3. מסד הנתונים התפעולי, ואחריו הטבלאות והנתונים. השלב הזה חייב לקדום ל־Ontop, שקורא את התצוגות בסכימה `kg`:

```powershell
docker compose up -d --wait postgres
```

```powershell
uv run bitpay setup
```

4. כל שאר הרכיבים. הבנייה הראשונה ארוכה:

```powershell
uv run bitpay lake-up
```

יש להריץ את הפקודה פעם שנייה ולוודא שגם היא מצליחה: בהרצה חוזרת הקטלוג כבר קיים. כדאי גם לשלוח הודעת JSON שבורה אחת ולוודא שהיא מגיעה ל־`rejected-events` והעבודה ב־Flink ממשיכה.

5. ב־`.env` לשנות ל־`LAKE_ENABLED=true`, ולוודא `GRAPH_BACKEND=ontop`.

6. הראיה המרכזית: שש פעולות, פרסום חוזר, צרכן שהופעל מחדש והתאמה לספר. נכתבת אל `evidence/lake_acceptance.json`:

```powershell
uv run bitpay lake-check
```

7. שחזור האגם מתיבת האירועים, כשהאירועים החדשים נשלחים ראשונים:

```powershell
uv run bitpay lake-recover
```

8. לוחות הבקרה והייצוא אל `superset/export/dashboards.zip`:

```powershell
uv run bitpay dashboards
```

9. הבדיקות האוטומטיות של החלק הזה:

```powershell
$env:BITPAY_LAKE_TESTS = "1"; uv run pytest -q tests/test_10_lake_containers.py
```

10. הפעלה רגילה, בשלושה חלונות נפרדים:

```powershell
uv run bitpay serve
```

```powershell
uv run bitpay relay
```

```powershell
uv run bitpay ui
```

## מה צריך לראות

| שלב | תוצאה צפויה | מצב |
|---|---|---|
| `docker compose config` | אין שגיאה | לא אומת |
| `lake-up` | כל השירותים healthy, Job אחד בשם `bitpay-lake` ב־Flink, נקודת ביקורת אחת לפחות | לא אומת |
| `lake-check` | `six_operations_agree: true`, `totals_reconciled: true` | לא אומת |
| `before_arrival` בקובץ הראיות | `PENDING` בטבלת האגם ובמגש | לא אומת |
| `lake-recover` | `differences` ריק | לא אומת |
| Superset | שלושה לוחות. `manager_b001` רואה רק את B001 | לא אומת |
| פעולה חדשה | אחרי ריענון מופיעה בלוח עם זמן נתונים חדש | לא אומת |
| Ontop | שמונה השאילתות מחזירות את אותן תשובות כמו `GRAPH_BACKEND=local` | לא אומת |

## ייבוא לוח הבקרה במחשב אחר

ב־Superset: Settings, ואז Import dashboards, ולבחור את `dashboards.zip`. הסיסמאות אינן בייצוא, ולכן Superset יבקש את הסיסמה של כל חשבון Cube. הן נמצאות ב־`.env` המקומי: `CUBE_SQL_ADMIN_PASSWORD`, `CUBE_SQL_B001_PASSWORD`, `CUBE_SQL_B002_PASSWORD`. אפשר גם להריץ `uv run bitpay dashboards`, שבונה הכול מחדש מתוך `src/bitpay/lake/dashboards.py`.

## נקודות שכדאי לבדוק קודם אם משהו נכשל

- **מדדי יחס ב־Cube:** `completion_rate`, `acceptance_rate` ו־`block_rate` כתובים כמדדים שמפנים למדדים אחרים. זו הצורה המתועדת, אך היא לא הופיעה במטלה 3 שכבר רצה.
- **שני Topics במקור אחד:** ה־Pipeline קורא `payment-operations;business-entities` ממקור אחד. במטלה 3 היו שני מקורות.
- **אזורי זמן ב־Doris:** `CONVERT_TZ(..., 'UTC', 'Asia/Jerusalem')` קובע את החודש העסקי.
- **`get_json_string` על מערך:** משמש ב־`reason_codes` וב־`source_document_ids`.

## איפוס

הפקודה מוחקת את כל הנתונים של הפרויקט הזה ב־Docker, ורק שלו:

```powershell
docker compose down --volumes
```
