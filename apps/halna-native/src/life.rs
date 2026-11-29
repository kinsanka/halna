//! Existing SQLite/HTTP contract, reimplemented without a Python runtime.
use crate::random::Rng;
use chrono::{DateTime, Duration, FixedOffset, NaiveDate, SecondsFormat, TimeZone, Utc};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};
pub type Time = DateTime<FixedOffset>;
#[derive(Debug)]
pub struct Error {
    pub status: u16,
    pub message: String,
}
impl Error {
    pub fn invalid(s: impl Into<String>) -> Self {
        Self {
            status: 422,
            message: s.into(),
        }
    }
    pub fn conflict(s: impl Into<String>) -> Self {
        Self {
            status: 409,
            message: s.into(),
        }
    }
}
impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Self {
            status: 500,
            message: e.to_string(),
        }
    }
}
impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Self {
            status: 500,
            message: e.to_string(),
        }
    }
}
impl From<serde_json::Error> for Error {
    fn from(e: serde_json::Error) -> Self {
        Self::invalid(e.to_string())
    }
}
pub type Result<T> = std::result::Result<T, Error>;
pub fn now() -> Time {
    Utc::now().with_timezone(&FixedOffset::east_opt(28800).unwrap())
}
pub fn parse(s: &str) -> Result<Time> {
    DateTime::parse_from_rfc3339(s)
        .map(|v| v.with_timezone(&FixedOffset::east_opt(28800).unwrap()))
        .map_err(|_| Error::invalid("时间必须包含时区"))
}
pub fn ts(t: Time) -> String {
    t.to_rfc3339_opts(SecondsFormat::Secs, false)
}
fn midnight(d: NaiveDate) -> Time {
    FixedOffset::east_opt(28800)
        .unwrap()
        .from_local_datetime(&d.and_hms_opt(0, 0, 0).unwrap())
        .unwrap()
}
fn date(s: &str) -> Result<NaiveDate> {
    NaiveDate::parse_from_str(s, "%Y-%m-%d").map_err(|_| Error::invalid("无效日期"))
}
pub fn strv(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}
fn iv(v: &Value) -> i64 {
    v.as_i64().unwrap_or(0)
}
fn fv(v: &Value) -> f64 {
    v.as_f64().unwrap_or(0.)
}
fn arr(v: &Value) -> Vec<Value> {
    v.as_array().cloned().unwrap_or_default()
}
fn count(v: &Value) -> BTreeMap<String, i64> {
    let mut m = BTreeMap::new();
    for x in arr(v) {
        *m.entry(strv(&x).into()).or_insert(0) += 1;
    }
    m
}
fn round3(v: f64) -> f64 {
    (v * 1000.).round_ties_even() / 1000.
}
fn unique(xs: Vec<Value>) -> Vec<Value> {
    let mut out = vec![];
    for v in xs {
        if !out.contains(&v) {
            out.push(v);
        }
    }
    out
}
pub struct Engine {
    pub root: PathBuf,
    pub database: PathBuf,
    pub config: Value,
    pub catalog: Value,
    pub objects: Value,
    pub hints: Value,
    pub connected: bool,
    object_index: std::collections::HashMap<String, usize>,
    name_index: std::collections::HashMap<String, usize>,
}
impl Engine {
    pub fn new(root: &Path, database: PathBuf, connected: bool) -> Result<Self> {
        let read = |n: &str| -> Result<Value> {
            Ok(serde_json::from_slice(&fs::read(
                root.join("data").join(n),
            )?)?)
        };
        let mut e = Self {
            root: root.into(),
            database,
            config: read("config.json")?,
            catalog: read("catalog.json")?,
            objects: read("objects.json")?,
            hints: read("activity_states.json")?,
            connected,
            object_index: std::collections::HashMap::new(),
            name_index: std::collections::HashMap::new(),
        };
        for (i, o) in arr(&e.objects["objects"]).iter().enumerate() {
            if e.object_index.insert(strv(&o["id"]).into(), i).is_some() {
                return Err(Error::invalid("物品ID重复"));
            }
            let mut names = arr(&o["aliases"]);
            names.push(o["name"].clone());
            for n in names {
                if e.name_index.insert(strv(&n).into(), i).is_some() {
                    return Err(Error::invalid("物品名称或别名重复"));
                }
            }
        }
        if e.config.get("food_restock_remaining").is_none() {
            e.config["food_restock_remaining"] = json!(2);
        }
        e.validate()?;
        if let Some(p) = e.database.parent() {
            fs::create_dir_all(p)?;
        }
        let db = e.db()?;
        db.execute_batch("PRAGMA journal_mode=WAL;CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1),body TEXT NOT NULL);CREATE TABLE IF NOT EXISTS plans(day TEXT PRIMARY KEY,body TEXT NOT NULL);CREATE TABLE IF NOT EXISTS events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT UNIQUE NOT NULL,at TEXT NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL);CREATE TABLE IF NOT EXISTS commands(request_id TEXT PRIMARY KEY,digest TEXT NOT NULL,body TEXT NOT NULL);")?;
        Ok(e)
    }
    fn validate(&self) -> Result<()> {
        let c = &self.config;
        for k in [
            "rice_per_meal_g",
            "rice_purchase_g",
            "drink_per_meal_ml",
            "drink_purchase_ml",
            "basket_target",
            "onion_minimum",
            "catchup_days",
        ] {
            if c[k].as_i64().filter(|v| *v > 0).is_none() {
                return Err(Error::invalid(format!("{k} 必须为正整数")));
            }
        }
        if iv(&c["basket_target"]) < 10 || iv(&c["onion_minimum"]) >= iv(&c["basket_target"]) {
            return Err(Error::invalid("购物目标至少10份，葱保底须少于总份数"));
        }
        if c["food_restock_remaining"]
            .as_i64()
            .filter(|v| *v >= 0 && *v < iv(&c["basket_target"]) - iv(&c["onion_minimum"]) - 3)
            .is_none()
        {
            return Err(Error::invalid("补菜阈值无效"));
        }
        for k in [
            "wake_minute",
            "lunch_minute",
            "dinner_minute",
            "bedtime_minute",
        ] {
            if c[k].as_i64().filter(|v| (0..1440).contains(v)).is_none() {
                return Err(Error::invalid("饭点时间无效"));
            }
        }
        if !["dry", "cooked"].contains(&strv(&c["rice_measure"]))
            || !["total", "per_type"].contains(&strv(&c["drink_purchase_scope"]))
            || strv(&c["seed"]).is_empty()
            || !(1. ..=10.).contains(&fv(&c["cooked_to_dry_ratio"]))
            || iv(&c["rice_per_meal_g"]) > iv(&c["rice_purchase_g"])
            || iv(&c["drink_per_meal_ml"]) > iv(&c["drink_purchase_ml"])
        {
            return Err(Error::invalid("库存或随机种子配置无效"));
        }
        let ingredients = arr(&self.catalog["ingredients"]);
        if c["weights"].as_object().map(|v| v.len()).unwrap_or(0) != ingredients.len() {
            return Err(Error::invalid("食材权重必须完整"));
        }
        for i in ingredients {
            if fv(&c["weights"][strv(&i["name"])]) <= 0. {
                return Err(Error::invalid("食材权重必须为正数"));
            }
        }
        Ok(())
    }
    fn db(&self) -> Result<Connection> {
        let d = Connection::open(&self.database)?;
        d.busy_timeout(std::time::Duration::from_secs(15))?;
        Ok(d)
    }
    fn tx<F, T>(&self, f: F) -> Result<T>
    where
        F: FnOnce(&Connection) -> Result<T>,
    {
        let d = self.db()?;
        d.execute_batch("BEGIN IMMEDIATE")?;
        match f(&d) {
            Ok(v) => {
                d.execute_batch("COMMIT")?;
                Ok(v)
            }
            Err(e) => {
                let _ = d.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    }
    fn query(&self, d: &Connection, sql: &str, key: &str) -> Result<Option<Value>> {
        let s: Option<String> = d.query_row(sql, [key], |r| r.get(0)).optional()?;
        s.map(|s| serde_json::from_str(&s).map_err(Into::into))
            .transpose()
    }
    fn logged(&self, d: &Connection, key: &str) -> Result<bool> {
        Ok(
            d.query_row("SELECT 1 FROM events WHERE event_key=?", [key], |r| {
                r.get::<_, i32>(0)
            })
            .optional()?
            .is_some(),
        )
    }
    fn log(&self, d: &Connection, key: &str, t: Time, kind: &str, body: &Value) -> Result<()> {
        d.execute(
            "INSERT OR IGNORE INTO events(event_key,at,kind,body) VALUES(?,?,?,?)",
            params![key, ts(t), kind, body.to_string()],
        )?;
        Ok(())
    }
    fn save(&self, d: &Connection, s: &Value) -> Result<()> {
        d.execute(
            "INSERT INTO state VALUES(1,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
            [s.to_string()],
        )?;
        Ok(())
    }
    fn load(&self, d: &Connection, t: Time) -> Result<Value> {
        let text: Option<String> = d
            .query_row("SELECT body FROM state WHERE id=1", [], |r| r.get(0))
            .optional()?;
        let mut s = if let Some(text) = text {
            serde_json::from_str(&text)?
        } else {
            let mut s = json!({"schema":"halna.life.v1","revision":0,"initialized_at":ts(t),"start_day":t.date_naive().to_string(),"updated_at":ts(midnight(t.date_naive())),"stock":[],"rice_g":0,"drinks_ml":{},"shopping_count":0,"last_meal":null,"last_interaction":null,"clothing":{"outfit":"家居服 1","dirty":0,"laundry":"无待洗衣物"},"mood":null,"baby":{"last_care":null},"override":null,"paused":null});
            for n in arr(&self.catalog["drinks"]) {
                s["drinks_ml"][strv(&n)] = json!(0);
            }
            self.shop(d, &mut s, midnight(t.date_naive()), "initial", true)?;
            s
        };
        if !s["mood"].is_null() && s["mood"]["source"] != "dialogue" {
            s["mood"] = Value::Null;
            let mut st=d.prepare("SELECT at,body FROM events WHERE kind='command' AND json_extract(body,'$.kind')='emotion' ORDER BY sequence")?;
            let rows =
                st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;
            for row in rows {
                let (at, b) = row?;
                let p: Value = serde_json::from_str(&b)?;
                let v = if s["mood"].is_null() {
                    0.55
                } else {
                    fv(&s["mood"]["valence"])
                };
                let a = if s["mood"].is_null() {
                    0.30
                } else {
                    fv(&s["mood"]["arousal"])
                };
                s["mood"] = json!({"valence":(v+fv(&p["valence_delta"])).clamp(0.,1.),"arousal":(a+fv(&p["arousal_delta"])).clamp(0.,1.),"cause":p["cause"],"at":at,"source":"dialogue"});
            }
        }
        Ok(s)
    }
    fn stock(&self, d: &Connection, s: &mut Value, t: Time) -> Result<BTreeMap<String, i64>> {
        let mut valid = vec![];
        let mut expired = vec![];
        for l in arr(&s["stock"]) {
            let end = parse(strv(&l["expires_at"]))?;
            if end <= t && iv(&l["portions"]) > 0 {
                expired.push(l.clone());
            }
            if end > t && iv(&l["portions"]) > 0 {
                valid.push(l);
            }
        }
        if !expired.is_empty() {
            self.log(
                d,
                &format!("expire:{}", ts(t)),
                t,
                "inventory",
                &json!({"expired":expired}),
            )?;
        }
        s["stock"] = json!(valid);
        let mut c = BTreeMap::new();
        for i in arr(&self.catalog["ingredients"]) {
            c.insert(strv(&i["name"]).into(), 0);
        }
        for l in arr(&s["stock"]) {
            *c.entry(strv(&l["name"]).into()).or_insert(0) += iv(&l["portions"]);
        }
        Ok(c)
    }
    fn food_count(c: &BTreeMap<String, i64>) -> i64 {
        c.iter()
            .filter(|(k, _)| k.as_str() != "葱")
            .map(|(_, v)| *v)
            .sum()
    }
    fn restock(&self, c: &BTreeMap<String, i64>) -> bool {
        Self::food_count(c) <= iv(&self.config["food_restock_remaining"])
            || !arr(&self.catalog["recipes"]).iter().any(|r| {
                count(&r["ingredients"])
                    .iter()
                    .all(|(n, q)| n == "葱" || c.get(n).unwrap_or(&0) >= q)
            })
    }
    fn rice_cost(&self) -> i64 {
        let n = fv(&self.config["rice_per_meal_g"]);
        if self.config["rice_measure"] == "dry" {
            n as i64
        } else {
            (n / fv(&self.config["cooked_to_dry_ratio"])).ceil() as i64
        }
    }
    fn add_stock(
        &self,
        s: &mut Value,
        c: &mut BTreeMap<String, i64>,
        p: &mut BTreeMap<String, i64>,
        name: &str,
        n: i64,
        t: Time,
    ) {
        if n <= 0 {
            return;
        }
        *c.entry(name.into()).or_default() += n;
        *p.entry(name.into()).or_default() += n;
        let days = arr(&self.catalog["ingredients"])
            .iter()
            .find(|x| x["name"] == name)
            .map(|x| iv(&x["rotation_days"]))
            .unwrap_or(0);
        s["stock"].as_array_mut().unwrap().push(json!({"name":name,"portions":n,"bought_at":ts(t),"expires_at":ts(t+Duration::days(days))}));
    }
    fn shop(
        &self,
        d: &Connection,
        s: &mut Value,
        t: Time,
        label: &str,
        bootstrap: bool,
    ) -> Result<()> {
        let mut c = self.stock(d, s, t)?;
        let mut rng = Rng::new(
            strv(&self.config["seed"]),
            &format!("shopping:{}:{}:{label}", ts(t), iv(&s["shopping_count"])),
        );
        let mut purchases = BTreeMap::new();
        let refill = bootstrap || self.restock(&c);
        if refill || c.get("葱").copied().unwrap_or(0) == 0 {
            let n = (iv(&self.config["onion_minimum"]) - c.get("葱").copied().unwrap_or(0)).max(0);
            self.add_stock(s, &mut c, &mut purchases, "葱", n, t);
        }
        if refill {
            for g in ["vegetable", "protein"] {
                let names: Vec<String> = arr(&self.catalog["ingredients"])
                    .iter()
                    .filter(|i| i["group"] == g)
                    .map(|i| strv(&i["name"]).into())
                    .collect();
                let weights: Vec<f64> = names
                    .iter()
                    .map(|n| fv(&self.config["weights"][n]))
                    .collect();
                while names
                    .iter()
                    .map(|n| c.get(n).copied().unwrap_or(0))
                    .sum::<i64>()
                    < 3
                {
                    let n = &names[rng.weighted(&weights)];
                    self.add_stock(s, &mut c, &mut purchases, n, 1, t);
                }
            }
            let target = rng.normal(
                fv(&self.config["basket_target"]),
                1.5,
                iv(&self.config["basket_target"]) - 3,
                iv(&self.config["basket_target"]) + 3,
            ) - iv(&self.config["onion_minimum"]);
            let pairs: Vec<(&String, &Value)> = self.config["weights"]
                .as_object()
                .unwrap()
                .iter()
                .filter(|(n, _)| n.as_str() != "葱")
                .collect();
            let ws: Vec<f64> = pairs.iter().map(|(_, v)| fv(v)).collect();
            while Self::food_count(&c) < target {
                let n = pairs[rng.weighted(&ws)].0;
                self.add_stock(s, &mut c, &mut purchases, n, 1, t);
            }
        }
        let rice = if iv(&s["rice_g"]) < self.rice_cost() * 3 {
            iv(&self.config["rice_purchase_g"])
        } else {
            0
        };
        s["rice_g"] = json!(iv(&s["rice_g"]) + rice);
        let mut drinks = vec![];
        let ml = iv(&self.config["drink_per_meal_ml"]);
        let types = arr(&self.catalog["drinks"]);
        if self.config["drink_purchase_scope"] == "per_type" {
            drinks = types
                .iter()
                .filter(|n| iv(&s["drinks_ml"][strv(n)]) < ml)
                .cloned()
                .collect();
        } else {
            let amounts: Vec<i64> = s["drinks_ml"]
                .as_object()
                .unwrap()
                .values()
                .map(iv)
                .collect();
            if amounts.iter().sum::<i64>() < ml * 3
                || amounts.iter().max().copied().unwrap_or(0) < ml
            {
                drinks.push(types[rng.choice(types.len())].clone());
            }
        }
        let mut beverages = Map::new();
        for n in drinks {
            let name = strv(&n);
            let amt = iv(&self.config["drink_purchase_ml"]);
            s["drinks_ml"][name] = json!(iv(&s["drinks_ml"][name]) + amt);
            beverages.insert(name.into(), json!(amt));
        }
        if !purchases.is_empty() || rice > 0 || !beverages.is_empty() {
            s["shopping_count"] = json!(iv(&s["shopping_count"]) + 1);
            self.log(d,&format!("shopping:{}",iv(&s["shopping_count"])),t,if bootstrap{"bootstrap"}else{"shopping"},&json!({"items":purchases,"rice_g":rice,"drinks_ml":beverages,"note":if bootstrap{"初始模拟库存"}else if refill{"菜接近吃完后补货"}else{"单独补充葱、大米或饮品"},"food_restock":refill}))?;
        }
        Ok(())
    }
    fn needs_stock(&self, s: &Value, t: Time) -> Result<bool> {
        let mut c = BTreeMap::new();
        for l in arr(&s["stock"]) {
            if parse(strv(&l["expires_at"]))? > t + Duration::minutes(60) {
                *c.entry(strv(&l["name"]).into()).or_default() += iv(&l["portions"]);
            }
        }
        Ok(self.restock(&c)
            || c.get("葱").copied().unwrap_or(0) == 0
            || iv(&s["rice_g"]) < self.rice_cost() * 3
            || s["drinks_ml"]
                .as_object()
                .unwrap()
                .values()
                .map(iv)
                .max()
                .unwrap_or(0)
                < iv(&self.config["drink_per_meal_ml"]))
    }
    fn cook(&self, d: &Connection, s: &mut Value, t: Time, meal: &str) -> Result<()> {
        let mut c = self.stock(d, s, t)?;
        let ml = iv(&self.config["drink_per_meal_ml"]);
        if self.restock(&c)
            || c.get("葱").copied().unwrap_or(0) == 0
            || iv(&s["rice_g"]) < self.rice_cost()
            || s["drinks_ml"]
                .as_object()
                .unwrap()
                .values()
                .map(iv)
                .max()
                .unwrap_or(0)
                < ml
        {
            self.shop(d, s, t, meal, false)?;
            c = self.stock(d, s, t)?;
        }
        let mut rng = Rng::new(
            strv(&self.config["seed"]),
            &format!("meal:{}:{meal}", ts(t)),
        );
        let mut chosen = vec![];
        let mut available = c.clone();
        for _ in 0..(rng.choice(2) + 1) {
            let pool: Vec<Value> = arr(&self.catalog["recipes"])
                .into_iter()
                .filter(|r| {
                    !chosen.contains(&r["name"])
                        && count(&r["ingredients"])
                            .iter()
                            .all(|(n, q)| available.get(n).unwrap_or(&0) >= q)
                })
                .collect();
            if pool.is_empty() {
                if chosen.is_empty() {
                    return Err(Error {
                        status: 500,
                        message: "补货后无食材齐全的菜品".into(),
                    });
                }
                break;
            }
            let recipe = &pool[rng.choice(pool.len())];
            chosen.push(recipe["name"].clone());
            for (n, q) in count(&recipe["ingredients"]) {
                *available.entry(n).or_default() -= q;
            }
        }
        let mut used = BTreeMap::new();
        let mut lots = arr(&s["stock"]);
        for (n, q) in &c {
            let amount = *q - available.get(n).copied().unwrap_or(0);
            if amount > 0 {
                used.insert(n.clone(), amount);
                let mut left = amount;
                let mut indices: Vec<usize> = (0..lots.len()).collect();
                indices.sort_by_key(|i| strv(&lots[*i]["expires_at"]).to_string());
                for i in indices {
                    if lots[i]["name"] == n.as_str() {
                        let take = left.min(iv(&lots[i]["portions"]));
                        lots[i]["portions"] = json!(iv(&lots[i]["portions"]) - take);
                        left -= take;
                    }
                }
                if left != 0 {
                    return Err(Error {
                        status: 500,
                        message: "库存预留失败".into(),
                    });
                }
            }
        }
        s["stock"] = json!(lots);
        s["rice_g"] = json!(iv(&s["rice_g"]) - self.rice_cost());
        let drinks: Vec<String> = s["drinks_ml"]
            .as_object()
            .unwrap()
            .iter()
            .filter(|(_, v)| iv(v) >= ml)
            .map(|(k, _)| k.clone())
            .collect();
        let drink = &drinks[rng.choice(drinks.len())];
        s["drinks_ml"][drink] = json!(iv(&s["drinks_ml"][drink]) - ml);
        s["last_meal"] = json!({"at":ts(t),"meal":meal,"dishes":chosen,"ingredients_used":used,"rice_g":self.config["rice_per_meal_g"],"rice_measure":self.config["rice_measure"],"dry_rice_used_g":self.rice_cost(),"drink":drink,"drink_ml":ml,"status":"准备中"});
        self.log(d, &format!("cook:{}", ts(t)), t, "cooking", &s["last_meal"])
    }
    fn clothes(&self, start: &str, day: NaiveDate) -> Result<Value> {
        let mut cursor = date(start)?;
        let mut cycle = 1;
        loop {
            let days = Rng::new(strv(&self.config["seed"]), &format!("clothes:{cursor}"))
                .normal(3., 0.65, 2, 4);
            let change = cursor + Duration::days(days);
            if day < change {
                return Ok(
                    json!({"cycle":cycle,"days":days,"worn_days":(day-cursor).num_days()+1,"wash_today":cycle>1&&day==cursor,"outfit":format!("家居服 {}",(cycle-1)%4+1)}),
                );
            }
            cursor = change;
            cycle += 1;
        }
    }
    fn add(
        events: &mut Vec<Value>,
        day: NaiveDate,
        t: Time,
        minutes: f64,
        name: &str,
        action: &str,
        extra: Value,
    ) -> Time {
        let end = t + Duration::milliseconds((minutes * 60000.).round() as i64);
        let mut e = json!({"id":format!("{day}:{}",events.len()),"start":ts(t),"end":ts(end),"name":name,"action":action,"location":"家里","items":[]});
        if let Some(m) = extra.as_object() {
            for (k, v) in m {
                e[k] = v.clone();
            }
        }
        events.push(e);
        end
    }
    fn meal(
        &self,
        ev: &mut Vec<Value>,
        day: NaiveDate,
        t: Time,
        name: &str,
        rng: &mut Rng,
    ) -> Time {
        let t = Self::add(
            ev,
            day,
            t,
            15.,
            "查看库存，需要时去超市补货",
            "stockcheck",
            json!({"location":"厨房"}),
        );
        let t = Self::add(
            ev,
            day,
            t,
            rng.normal(30., 5., 20, 40) as f64,
            &format!("准备{name}"),
            "cook",
            json!({"meal":name,"location":"厨房","items":["锅","餐具"]}),
        );
        let t = Self::add(
            ev,
            day,
            t,
            20.,
            &format!("吃{name}"),
            "eat",
            json!({"meal":name,"location":"餐桌"}),
        );
        let t = Self::add(
            ev,
            day,
            t,
            5.,
            "饭后喝饮品",
            "activity",
            json!({"items":["杯子"]}),
        );
        Self::add(
            ev,
            day,
            t,
            12.,
            "收拾餐具",
            "activity",
            json!({"location":"厨房","items":["餐具"]}),
        )
    }
    fn fill(
        &self,
        ev: &mut Vec<Value>,
        choices: &mut Map<String, Value>,
        day: NaiveDate,
        mut t: Time,
        end: Time,
        period: &str,
        required: &str,
        rng: &mut Rng,
    ) {
        if required == "wash" {
            choices.insert(period.into(), json!("洗衣服、晾衣服"));
            t = Self::add(
                ev,
                day,
                t,
                35.,
                "洗衣服",
                "wash",
                json!({"items":["待洗衣物","洗衣机"],"period":period,"selection":true}),
            );
            t = Self::add(
                ev,
                day,
                t,
                10.,
                "晾衣服",
                "hang",
                json!({"location":"阳台","items":["衣架"],"period":period,"linked":true}),
            );
        } else if required == "collect" {
            choices.insert(period.into(), json!("收衣服"));
            t = Self::add(
                ev,
                day,
                t,
                10.,
                "收衣服",
                "collect",
                json!({"location":"阳台","items":["晾晒的衣服"],"period":period,"selection":true}),
            );
        } else if (end - t).num_seconds() >= 600 {
            let pool: Vec<Value> = arr(&self.catalog["activities"][period])
                .into_iter()
                .filter(|a| a["action"] != "wash" && a["action"] != "collect")
                .collect();
            let a = &pool[rng.choice(pool.len())];
            let n = rng
                .normal(
                    fv(&a["minutes"]),
                    (iv(&a["minutes"]) / 5).max(2) as f64,
                    10,
                    100,
                )
                .min((end - t).num_seconds() / 60);
            choices.insert(period.into(), a["name"].clone());
            let action = if a["action"] == "shopping" {
                "stockcheck"
            } else if a["action"].is_null() {
                "activity"
            } else {
                strv(&a["action"])
            };
            t = Self::add(
                ev,
                day,
                t,
                n as f64,
                strv(&a["name"]),
                action,
                json!({"location":a.get("location").cloned().unwrap_or(json!("家里")),"items":a.get("items").cloned().unwrap_or(json!([])),"period":period,"selection":true}),
            );
        }
        if t < end {
            Self::add(
                ev,
                day,
                t,
                (end - t).num_seconds() as f64 / 60.,
                "自由时间",
                "rest",
                json!({"period":period,"background":true}),
            );
        }
    }
    fn plan(&self, d: &Connection, s: &Value, day: NaiveDate) -> Result<Value> {
        let key = day.to_string();
        if let Some(saved) = self.query(d, "SELECT body FROM plans WHERE day=?", &key)? {
            if saved["selection_policy"] == "one_per_period_v1"
                && saved["random_policy"] == "uniform_choices_normal_quantity_time_v1"
            {
                return Ok(saved);
            }
            let started = d
                .query_row(
                    "SELECT 1 FROM events WHERE kind='activity' AND event_key LIKE ? LIMIT 1",
                    [format!("{key}:%")],
                    |r| r.get::<_, i32>(0),
                )
                .optional()?
                .is_some();
            if started
                || arr(&saved["events"])
                    .iter()
                    .any(|e| e["temporary"] == true || e["interrupted"] == true)
            {
                return Ok(saved);
            }
            d.execute("DELETE FROM plans WHERE day=?", [&key])?;
        }
        let mut rng = Rng::new(strv(&self.config["seed"]), &format!("plan:{key}"));
        let base = midnight(day);
        let shift = rng.normal(0., 12., -35, 35);
        let mut wake = base + Duration::minutes(iv(&self.config["wake_minute"]) + shift);
        if let Some(p) = self.query(
            d,
            "SELECT body FROM plans WHERE day=?",
            &(day - Duration::days(1)).to_string(),
        )? {
            wake = wake.max(
                parse(strv(&p["bedtime"]))? + Duration::minutes(rng.normal(480., 10., 450, 510)),
            );
        }
        let bedtime = base
            + Duration::minutes(
                iv(&self.config["bedtime_minute"]) + shift + rng.normal(0., 8., -20, 20),
            );
        let clothes = self.clothes(strv(&s["start_day"]), day)?;
        let mut events = vec![];
        let mut cursor = Self::add(
            &mut events,
            day,
            wake,
            15.,
            "起床洗漱",
            "wake",
            json!({"location":"浴室","items":["牙刷","毛巾"]}),
        );
        cursor = Self::add(
            &mut events,
            day,
            cursor,
            10.,
            "看看宝宝",
            "baby",
            json!({"items":["婴儿床"]}),
        );
        if rng.choice(2) == 0 {
            cursor = Self::add(
                &mut events,
                day,
                cursor,
                15.,
                "给宝宝喂奶",
                "baby",
                json!({"items":["奶瓶"]}),
            );
        }
        cursor = Self::add(
            &mut events,
            day,
            cursor,
            5.,
            "换衣服",
            "clothes",
            json!({"items":[clothes["outfit"]]}),
        );
        cursor = self.meal(&mut events, day, cursor, "早餐", &mut rng);
        let lunch = base + Duration::minutes(iv(&self.config["lunch_minute"]) + shift - 35);
        let dinner = base + Duration::minutes(iv(&self.config["dinner_minute"]) + shift - 35);
        let wash = clothes["wash_today"] == true;
        if lunch <= cursor + Duration::minutes(if wash { 45 } else { 0 })
            || dinner <= lunch + Duration::hours(1)
            || bedtime <= dinner + Duration::hours(2)
        {
            return Err(Error::invalid("饭点或睡眠配置导致日程重叠"));
        }
        let mut choices = Map::new();
        self.fill(
            &mut events,
            &mut choices,
            day,
            cursor,
            lunch,
            "morning",
            if wash { "wash" } else { "" },
            &mut rng,
        );
        cursor = self.meal(&mut events, day, lunch, "午餐", &mut rng);
        let evening = cursor.max(base + Duration::minutes(17 * 60 + shift));
        self.fill(
            &mut events,
            &mut choices,
            day,
            cursor,
            evening,
            "afternoon",
            "",
            &mut rng,
        );
        self.fill(
            &mut events,
            &mut choices,
            day,
            evening,
            dinner,
            "evening",
            if wash { "collect" } else { "" },
            &mut rng,
        );
        cursor = self.meal(&mut events, day, dinner, "晚餐", &mut rng);
        cursor = Self::add(
            &mut events,
            day,
            cursor,
            20.,
            "洗澡",
            "activity",
            json!({"location":"浴室","items":["毛巾"]}),
        );
        cursor = Self::add(
            &mut events,
            day,
            cursor,
            5.,
            "换睡衣",
            "pajamas",
            json!({"items":["睡衣"]}),
        );
        self.fill(
            &mut events,
            &mut choices,
            day,
            cursor,
            bedtime,
            "night",
            "",
            &mut rng,
        );
        let plan = json!({"date":key,"wake":ts(wake),"bedtime":ts(bedtime),"clothing":clothes,"events":events,"opportunities":[{"name":"跟伴侣谈心","requires":"实际交流"},{"name":"伴侣亲密相处","requires":"双方明确选择"}],"origin":"seeded_simulation","seed_scheme":"date+event","normal_sampler":"ziggurat_128_v1","selection_policy":"one_per_period_v1","period_choices":choices,"random_policy":"uniform_choices_normal_quantity_time_v1"});
        d.execute(
            "INSERT INTO plans VALUES(?,?)",
            params![key, plan.to_string()],
        )?;
        Ok(plan)
    }
    fn effect(&self, d: &Connection, s: &mut Value, event: &mut Value, edge: &str) -> Result<()> {
        let t = parse(strv(&event[edge]))?;
        let key = format!("{}:{edge}", strv(&event["id"]));
        if self.logged(d, &key)? {
            return Ok(());
        }
        let action = strv(&event["action"]).to_string();
        let mut detail = json!({"name":event["name"],"edge":edge,"action":action,"planned_id":event["id"],"origin":"simulated_life"});
        if edge == "start" {
            match action.as_str() {
                "stockcheck" => {
                    let need = self.needs_stock(s, t)?;
                    event["name"] = json!(if need {
                        "去超市补货"
                    } else {
                        "查看库存"
                    });
                    event["location"] = json!(if need { "超市" } else { "厨房" });
                    event["items"] = if need {
                        json!(["购物袋"])
                    } else {
                        json!([])
                    };
                    event["restock_required"] = json!(need);
                    let day = t.date_naive().to_string();
                    let mut p = self
                        .query(d, "SELECT body FROM plans WHERE day=?", &day)?
                        .ok_or_else(|| Error::invalid("缺少日程"))?;
                    for e in p["events"].as_array_mut().unwrap() {
                        if e["id"] == event["id"] {
                            *e = event.clone();
                        }
                    }
                    d.execute(
                        "UPDATE plans SET body=? WHERE day=?",
                        params![p.to_string(), day],
                    )?;
                    detail["name"] = event["name"].clone();
                }
                "cook" => self.cook(d, s, t, strv(&event["meal"]))?,
                "clothes" => {
                    let c = self.clothes(strv(&s["start_day"]), t.date_naive())?;
                    s["clothing"]["outfit"] = c["outfit"].clone();
                    if c["wash_today"] == true {
                        s["clothing"]["dirty"] = json!(iv(&s["clothing"]["dirty"]) + 1);
                        s["clothing"]["laundry"] = json!("待洗");
                    }
                }
                "pajamas" => s["clothing"]["outfit"] = json!("睡衣"),
                "wash" => {
                    if iv(&s["clothing"]["dirty"]) <= 0 {
                        return Err(Error::invalid("没有待洗衣物"));
                    }
                    s["clothing"]["laundry"] = json!("洗涤中");
                }
                "shopping" => self.shop(d, s, t, strv(&event["id"]), false)?,
                "baby_food" => {
                    let c = self.stock(d, s, t)?;
                    let pool: Vec<Value> = arr(&self.catalog["baby_food"])
                        .into_iter()
                        .filter(|r| {
                            count(&r["ingredients"])
                                .iter()
                                .all(|(n, q)| c.get(n).unwrap_or(&0) >= q)
                        })
                        .collect();
                    detail["food"] = if pool.is_empty() {
                        Value::Null
                    } else {
                        pool[Rng::new(strv(&self.config["seed"]), &key).choice(pool.len())]["name"]
                            .clone()
                    };
                    detail["consumed"] = json!(false);
                    if pool.is_empty() {
                        detail["skipped_reason"] = json!("没有食材齐全的辅食");
                    }
                }
                "eat" => {
                    if !s["last_meal"].is_null() {
                        s["last_meal"]["status"] = json!("用餐中");
                    }
                }
                _ => {}
            }
        } else {
            match action.as_str() {
                "stockcheck" => {
                    if event["restock_required"] == true {
                        self.shop(d, s, t, strv(&event["id"]), false)?;
                    }
                }
                "wash" => s["clothing"]["laundry"] = json!("待晾"),
                "hang" => {
                    if s["clothing"]["laundry"] != "待晾" {
                        return Err(Error::invalid("衣物尚未洗完"));
                    }
                    s["clothing"]["laundry"] = json!("晾晒中");
                }
                "collect" => {
                    if s["clothing"]["laundry"] != "晾晒中" {
                        return Err(Error::invalid("衣物尚未晾晒"));
                    }
                    s["clothing"]["dirty"] = json!(0);
                    s["clothing"]["laundry"] = json!("已收好");
                }
                "baby" => s["baby"]["last_care"] = json!({"at":ts(t),"activity":event["name"]}),
                "baby_food" => {
                    let r = self.query(
                        d,
                        "SELECT body FROM events WHERE event_key=?",
                        &format!("{}:start", strv(&event["id"])),
                    )?;
                    if r.map(|r| !r["food"].is_null()).unwrap_or(false) {
                        s["baby"]["last_care"] = json!({"at":ts(t),"activity":event["name"]});
                    }
                }
                "eat" => {
                    if !s["last_meal"].is_null() {
                        s["last_meal"]["status"] = json!("已吃完");
                    }
                }
                _ => {}
            }
        }
        self.log(d, &key, t, "activity", &detail)
    }
    fn advance_state(&self, d: &Connection, s: &mut Value, requested: Time) -> Result<Value> {
        let last = parse(strv(&s["updated_at"]))?;
        if requested < last {
            return Ok(json!({"warning":"系统时间回退，保存进度保持不变","pending":false}));
        }
        let until = requested.min(last + Duration::days(iv(&self.config["catchup_days"])));
        let mut day = last.date_naive();
        let mut edges = vec![];
        while day <= until.date_naive() {
            let p = self.plan(d, s, day)?;
            for e in arr(&p["events"]) {
                for (edge, order) in [("start", 1), ("end", 0)] {
                    let at = parse(strv(&e[edge]))?;
                    if last <= at && at <= until {
                        edges.push((at, order, e.clone(), edge));
                    }
                }
            }
            day += Duration::days(1);
        }
        edges.sort_by_key(|x| (x.0, x.1));
        let mut updated: BTreeMap<String, Value> = BTreeMap::new();
        for (t, _, mut e, edge) in edges {
            if let Some(prior) = updated.get(strv(&e["id"])) {
                e = prior.clone();
            }
            s["updated_at"] = json!(ts(t));
            self.effect(d, s, &mut e, edge)?;
            updated.insert(strv(&e["id"]).into(), e);
        }
        s["updated_at"] = json!(ts(until));
        self.stock(d, s, until)?;
        if !s["override"].is_null() && parse(strv(&s["override"]["end"]))? <= until {
            s["override"] = Value::Null;
            s["paused"] = Value::Null;
        }
        s["revision"] = json!(iv(&s["revision"]) + 1);
        Ok(json!({"warning":null,"pending":until<requested}))
    }
    fn object(&self, id: &str) -> Value {
        self.object_index
            .get(id)
            .map(|i| self.objects["objects"][*i].clone())
            .unwrap_or(Value::Null)
    }
    fn object_name(&self, name: &str) -> Value {
        self.name_index
            .get(name)
            .map(|i| self.objects["objects"][*i].clone())
            .unwrap_or(Value::Null)
    }
    fn location(&self, a: &Value) -> Value {
        if a["location"] == "家里" {
            self.objects["activities"][strv(&a["name"])]
                .get("location")
                .cloned()
                .unwrap_or(json!("家里"))
        } else {
            a["location"].clone()
        }
    }
    fn describe(&self, a: &mut Value) {
        let p = &self.objects["activities"][strv(&a["name"])];
        let loc = self.location(a);
        let mut used = vec![];
        for n in arr(&a["items"]) {
            let o = self.object_name(strv(&n));
            used.push(if o.is_null() { n } else { o["name"].clone() });
        }
        let (holding, nearby) = if !p.is_null() {
            for id in arr(&p["used"]) {
                used.push(self.object(strv(&id))["name"].clone());
            }
            let phases = arr(&p["phases"]);
            let phase = phases
                .iter()
                .find(|x| fv(&a["progress"]) < fv(&x["until"]))
                .or(phases.last());
            let held = phase
                .map(|p| arr(&p["holding"]))
                .unwrap_or_default()
                .iter()
                .map(|id| self.object(strv(id))["name"].clone())
                .collect();
            let near = arr(&p["nearby"])
                .iter()
                .map(|id| self.object(strv(id))["name"].clone())
                .collect();
            (held, near)
        } else {
            (
                used.iter()
                    .filter(|n| self.object_name(strv(n))["handheld"] == true)
                    .cloned()
                    .collect::<Vec<_>>(),
                vec![],
            )
        };
        let holding: Vec<Value> = unique(holding)
            .into_iter()
            .take(iv(&self.objects["limits"]["holding"]) as usize)
            .collect();
        used.extend(holding.clone());
        let mut surroundings = nearby;
        for id in arr(&self.objects["rooms"][strv(&loc)]["anchors"]) {
            surroundings.push(self.object(strv(&id))["name"].clone());
        }
        let surroundings: Vec<Value> = unique(surroundings)
            .into_iter()
            .filter(|n| !holding.contains(n))
            .take(iv(&self.objects["limits"]["surroundings"]) as usize)
            .collect();
        a["location"] = loc;
        a["items"] = json!(unique(used));
        a["holding"] = json!(holding);
        a["surroundings"] = json!(surroundings);
    }
    fn current_raw(&self, d: &Connection, s: &Value, t: Time) -> Result<Value> {
        let p = self.plan(d, s, t.date_naive())?;
        let mut active = arr(&p["events"]).into_iter().find(|e| {
            parse(strv(&e["start"])).unwrap() <= t && t < parse(strv(&e["end"])).unwrap()
        });
        if active.is_none() {
            let prev = self.query(
                d,
                "SELECT body FROM plans WHERE day=?",
                &(t.date_naive() - Duration::days(1)).to_string(),
            )?;
            let wake = parse(strv(&p["wake"]))?;
            let bedtime = parse(strv(&p["bedtime"]))?;
            let start = if t < wake {
                if let Some(prev) = prev {
                    parse(strv(&prev["bedtime"]))?
                } else {
                    midnight(t.date_naive())
                }
            } else if t >= bedtime {
                bedtime
            } else {
                midnight(t.date_naive())
            };
            let sleep = t < wake || t >= bedtime;
            let end = if t < wake {
                p["wake"].clone()
            } else if sleep {
                self.plan(d, s, t.date_naive() + Duration::days(1))?["wake"].clone()
            } else {
                json!(ts(t + Duration::minutes(10)))
            };
            active = Some(
                json!({"name":if sleep{"睡觉"}else{"自己的时间"},"start":ts(start),"end":end,"location":if sleep{"卧室"}else{"家里"},"items":[],"action":if sleep{"sleep"}else{"activity"}}),
            );
        }
        let mut a = active.unwrap();
        let duration = a
            .get("total_seconds")
            .map(fv)
            .unwrap_or((parse(strv(&a["end"]))? - parse(strv(&a["start"]))?).num_seconds() as f64)
            .max(1.);
        let elapsed =
            fv(&a["elapsed_before"]) + (t - parse(strv(&a["start"]))?).num_seconds() as f64;
        a["progress"] = json!(round3((elapsed / duration).clamp(0., 1.)));
        Ok(a)
    }
    fn current(&self, d: &Connection, s: &Value, t: Time) -> Result<Value> {
        let mut a = self.current_raw(d, s, t)?;
        self.describe(&mut a);
        Ok(a)
    }
    fn hint(&self, name: &str, action: &str) -> Value {
        self.hints["names"]
            .get(name)
            .cloned()
            .or_else(|| self.hints["actions"].get(action).cloned())
            .unwrap_or(json!({"during":[],"after":[],"after_minutes":0}))
    }
    fn condition(&self, d: &Connection, s: &Value, t: Time, a: &Value) -> Result<Value> {
        if a["action"] == "baby_food" {
            if let Some(r) = self.query(
                d,
                "SELECT body FROM events WHERE event_key=?",
                &format!("{}:start", strv(&a["id"])),
            )? {
                if r["food"].is_null() {
                    return Ok(Value::Null);
                }
            }
        }
        let rule = self.hint(strv(&a["name"]), strv(&a["action"]));
        if !arr(&rule["during"]).is_empty() {
            return Ok(
                json!({"tags":rule["during"],"cause":format!("{}进行中",strv(&a["name"])),"phase":"during","since":a["start"],"until":a["end"]}),
            );
        }
        let p = self.plan(d, s, t.date_naive())?;
        let bedtime = parse(strv(&p["bedtime"]))?;
        if ["自由时间", "自己的时间"].contains(&strv(&a["name"]))
            && t < bedtime
            && bedtime - t <= Duration::minutes(30)
        {
            return Ok(
                json!({"tags":["临睡前较平静","节奏放缓"],"cause":"接近日常就寝时间","phase":"bedtime","since":ts(bedtime-Duration::minutes(30)),"until":ts(bedtime)}),
            );
        }
        let mut st=d.prepare("SELECT at,body FROM events WHERE kind='activity' AND at>=? AND at<=? AND json_extract(body,'$.edge')='end' ORDER BY at DESC,sequence DESC")?;
        let rows = st.query_map(params![ts(t - Duration::minutes(60)), ts(t)], |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })?;
        for r in rows {
            let (at, b) = r?;
            let e: Value = serde_json::from_str(&b)?;
            if e["action"] == "paused" {
                continue;
            }
            let h = self.hint(strv(&e["name"]), strv(&e["action"]));
            let until = parse(&at)? + Duration::minutes(iv(&h["after_minutes"]));
            if !arr(&h["after"]).is_empty() && t < until {
                return Ok(
                    json!({"tags":h["after"],"cause":format!("{}结束后",strv(&e["name"])),"phase":"after","since":at,"until":ts(until)}),
                );
            }
        }
        Ok(Value::Null)
    }
    fn snapshot_inner(&self, d: &Connection, s: &Value, status: Value) -> Result<Value> {
        let t = parse(strv(&s["updated_at"]))?;
        let a = self.current(d, s, t)?;
        let idle = if s["last_interaction"].is_null() {
            Value::Null
        } else {
            json!((t - parse(strv(&s["last_interaction"]))?)
                .num_seconds()
                .max(0))
        };
        let mut current = Map::new();
        for k in [
            "name",
            "location",
            "items",
            "holding",
            "surroundings",
            "start",
            "end",
            "progress",
        ] {
            current.insert(k.into(), a[k].clone());
        }
        let mut time = json!({"local":ts(t),"timezone":"Asia/Shanghai","source":"system_clock","network_checked_by_program":false});
        for (k, v) in status.as_object().unwrap() {
            time[k] = v.clone();
        }
        let mut mood = s["mood"].clone();
        if !mood.is_null() {
            mood["valence"] = json!(round3(fv(&mood["valence"])));
            mood["arousal"] = json!(round3(fv(&mood["arousal"])));
        }
        Ok(
            json!({"schema":"halna.life.v1","revision":s["revision"],"simulation":true,"time":time,"current":current,"last_meal":s["last_meal"],"clothing":s["clothing"],"baby":s["baby"],"mood":mood,"condition":self.condition(d,s,t,&a)?,"conversation":{"last_interaction":s["last_interaction"],"idle_seconds":idle,"topic_state":if idle.as_i64().map(|v|v>=1800).unwrap_or(false){"暂时放下"}else{"未判定"}},"paused":s["paused"],"interfaces":{"hermes_connected":self.connected,"delivery_enabled":false}}),
        )
    }
    fn cache_bundle(&self, t: Time) -> Result<(Value, Value, Time)> {
        self.tx(|d| {
            let mut s = self.load(d, t)?;
            let status = self.advance_state(d, &mut s, t)?;
            self.save(d, &s)?;
            let effective = parse(strv(&s["updated_at"]))?;
            let snapshot = self.snapshot_inner(d, &s, status)?;
            let raw = self.current_raw(d, &s, effective)?;
            let mut deadline =
                parse(strv(&raw["end"]))?.min(midnight(effective.date_naive() + Duration::days(1)));
            let plan = self.plan(d, &s, effective.date_naive())?;
            // Include every edge even if a temporary activity leaves a gap in the plan.
            for e in arr(&plan["events"]) {
                for key in ["start", "end"] {
                    let at = parse(strv(&e[key]))?;
                    if at > effective {
                        deadline = deadline.min(at);
                    }
                }
            }
            for lot in arr(&s["stock"]) {
                let at = parse(strv(&lot["expires_at"]))?;
                if iv(&lot["portions"]) > 0 && at > effective {
                    deadline = deadline.min(at);
                }
            }
            if let Some(until) = snapshot["condition"]["until"].as_str() {
                let at = parse(until)?;
                if at > effective {
                    deadline = deadline.min(at);
                }
            }
            let bedtime = parse(strv(&plan["bedtime"]))? - Duration::minutes(30);
            if bedtime > effective {
                deadline = deadline.min(bedtime);
            }
            if let Some(last) = s["last_interaction"].as_str() {
                let at = parse(last)? + Duration::minutes(30);
                if at > effective {
                    deadline = deadline.min(at);
                }
            }
            let start = parse(strv(&raw["start"]))?;
            let duration = raw
                .get("total_seconds")
                .map(fv)
                .unwrap_or((parse(strv(&raw["end"]))? - start).num_seconds() as f64)
                .max(1.);
            let phases = arr(&self.objects["activities"][strv(&raw["name"])]["phases"]);
            for phase in phases.iter().take(phases.len().saturating_sub(1)) {
                // Locate the exact first whole second crossing the rounded phase
                // boundary, including ties-to-even, without a second wakeup.
                let threshold = fv(&phase["until"]);
                let mut seconds =
                    ((threshold - 0.0005) * duration - fv(&raw["elapsed_before"])).ceil() as i64;
                while round3((fv(&raw["elapsed_before"]) + seconds as f64) / duration) < threshold {
                    seconds += 1;
                }
                let at = start + Duration::seconds(seconds);
                if at > effective {
                    deadline = deadline.min(at);
                }
            }
            if snapshot["time"]["pending"] == true {
                deadline = t + Duration::seconds(1);
            }
            Ok((snapshot, raw, deadline))
        })
    }
    pub fn advance(&self, t: Time) -> Result<Value> {
        self.tx(|d| {
            let mut s = self.load(d, t)?;
            let status = self.advance_state(d, &mut s, t)?;
            self.save(d, &s)?;
            self.snapshot_inner(d, &s, status)
        })
    }
    pub fn context(&self, t: Time) -> Result<Value> {
        Ok(context_from_snapshot(&self.advance(t)?))
    }
    pub fn timeline(&self, day: NaiveDate) -> Result<Value> {
        self.tx(|d| {
            let s = self.load(d, now())?;
            let current = parse(strv(&s["updated_at"]))?;
            if (day - current.date_naive()).num_days().abs() > 366 {
                return Err(Error::invalid("查看日期须在当前模拟日期前后一年内"));
            }
            let mut p = self.plan(d, &s, day)?;
            self.save(d, &s)?;
            for e in p["events"].as_array_mut().unwrap() {
                e["location"] = self.location(e);
                let h = self.hint(strv(&e["name"]), strv(&e["action"]));
                if !arr(&h["during"]).is_empty() || !arr(&h["after"]).is_empty() {
                    e["state_hint"] = h;
                }
                let start = parse(strv(&e["start"]))?;
                let end = parse(strv(&e["end"]))?;
                let done = self.logged(d, &format!("{}:end", strv(&e["id"])))?;
                e["status"] = json!(if e["interrupted"] == true && end <= current {
                    "interrupted"
                } else if done {
                    "completed"
                } else if start <= current && current < end {
                    "active"
                } else if end <= current {
                    "not_replayed"
                } else {
                    "planned"
                });
            }
            Ok(p)
        })
    }
    pub fn inventory(&self) -> Result<Value> {
        self.tx(|d|{let mut s=self.load(d,now())?;let t=parse(strv(&s["updated_at"]))?;let counts=self.stock(d,&mut s,t)?;self.save(d,&s)?;Ok(json!({"schema":"halna.life.v1","ingredients":counts,"lots":s["stock"],"rice_g":s["rice_g"],"drinks_ml":s["drinks_ml"],"shopping_count":s["shopping_count"]}))})
    }
    pub fn events(&self, limit: i64) -> Result<Value> {
        let d = self.db()?;
        let mut st =
            d.prepare("SELECT sequence,at,kind,body FROM events ORDER BY sequence DESC LIMIT ?")?;
        let rows = st.query_map([limit.clamp(1, 300)], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?;
        let mut out = vec![];
        for r in rows {
            let (seq, at, kind, b) = r?;
            out.push(json!({"sequence":seq,"at":at,"kind":kind,"detail":serde_json::from_str::<Value>(&b)?}));
        }
        Ok(json!(out))
    }
    pub fn objects_catalog(
        &self,
        room: Option<&str>,
        category: Option<&str>,
        handheld: Option<&str>,
    ) -> Result<Value> {
        let objs = arr(&self.objects["objects"]);
        let mut cats: Vec<String> = objs.iter().map(|o| strv(&o["category"]).into()).collect();
        cats.sort();
        cats.dedup();
        if room
            .map(|r| self.objects["rooms"].get(r).is_none())
            .unwrap_or(false)
        {
            return Err(Error::invalid("未找到物品库空间"));
        }
        if category
            .map(|c| !cats.contains(&c.to_string()))
            .unwrap_or(false)
        {
            return Err(Error::invalid("未找到物品分类"));
        }
        if handheld
            .map(|h| h != "true" && h != "false")
            .unwrap_or(false)
        {
            return Err(Error::invalid("handheld 仅支持 true/false"));
        }
        let mut out = vec![];
        for mut o in objs.clone() {
            if room.map(|r| o["room"] != r).unwrap_or(false)
                || category.map(|r| o["category"] != r).unwrap_or(false)
                || handheld
                    .map(|r| o["handheld"] != (r == "true"))
                    .unwrap_or(false)
            {
                continue;
            }
            let id = strv(&o["id"]);
            let acts: Vec<String> = self.objects["activities"]
                .as_object()
                .unwrap()
                .iter()
                .filter(|(_, p)| {
                    arr(&p["used"]).contains(&json!(id))
                        || arr(&p["nearby"]).contains(&json!(id))
                        || arr(&p["phases"])
                            .iter()
                            .any(|q| arr(&q["holding"]).contains(&json!(id)))
                })
                .map(|(k, _)| k.clone())
                .collect();
            o["activities"] = json!(acts);
            out.push(o);
        }
        Ok(
            json!({"version":self.objects["version"],"total":objs.len(),"count":out.len(),"rooms":self.objects["rooms"],"categories":cats,"objects":out,"limits":self.objects["limits"],"description":self.objects["description"]}),
        )
    }
    pub fn command(&self, p: &Value, t: Time) -> Result<Value> {
        if !p.is_object() {
            return Err(Error::invalid("命令必须是 JSON 对象"));
        }
        let id = strv(&p["request_id"]);
        if id.is_empty() || id.chars().count() > 128 {
            return Err(Error::invalid("需要1—128字符的 request_id"));
        }
        let kind = strv(&p["kind"]);
        if !["interaction", "emotion", "activity", "cancel_activity"].contains(&kind) {
            return Err(Error::invalid("不支持的命令类型"));
        }
        let digest = format!("{:x}", Sha256::digest(python_json(p).as_bytes()));
        self.tx(|d|{
        let old:Option<(String,String)>=d.query_row("SELECT digest,body FROM commands WHERE request_id=?",[id],|r|Ok((r.get(0)?,r.get(1)?))).optional()?;if let Some((hash,b))=old{if hash!=digest{return Err(Error::conflict("同一 request_id 不可携带不同命令"));}return Ok(serde_json::from_str(&b)?);}
        let mut s=self.load(d,t)?;let status=self.advance_state(d,&mut s,t)?;let effective=parse(strv(&s["updated_at"]))?;if effective>t||status["pending"]==true{return Err(Error::conflict("生活时间尚未同步；请等待校时/补算完成后重试"));}
        match kind{"interaction"=>s["last_interaction"]=json!(ts(effective)),"emotion"=>{let cause=strv(&p["cause"]);if cause.is_empty()||cause.chars().count()>160{return Err(Error::invalid("情绪需要1—160字符的具体原因"));}let zero=json!(0);let delta=p.get("valence_delta").unwrap_or(&zero);let arousal=p.get("arousal_delta").unwrap_or(&zero);for v in [delta,arousal]{if v.as_f64().filter(|v|v.is_finite()&&v.abs()<=0.2).is_none(){return Err(Error::invalid("情绪变化须为 -0.2—0.2 的有限数值"));}}let v=if s["mood"].is_null(){0.55}else{fv(&s["mood"]["valence"])};let a=if s["mood"].is_null(){0.30}else{fv(&s["mood"]["arousal"])};s["mood"]=json!({"valence":(v+fv(delta)).clamp(0.,1.),"arousal":(a+fv(arousal)).clamp(0.,1.),"cause":cause,"at":ts(effective),"source":"dialogue"});},
        "activity"=>{let name=strv(&p["name"]);let minutes=p.get("minutes").and_then(Value::as_i64).unwrap_or(if p.get("minutes").is_none(){30}else{0});if name.is_empty()||name.chars().count()>80||!(1..=180).contains(&minutes){return Err(Error::invalid("活动名称1—80字符，时长1—180分钟"));}let active=self.current(d,&s,effective)?;if !["activity","rest"].contains(&strv(&active["action"])){return Err(Error::conflict("当前为睡眠、用餐、育儿或家务，请完成后再安排临时活动"));}if !s["override"].is_null(){return Err(Error::conflict("已有临时活动，请先完成或取消"));}let mut plan=self.plan(d,&s,effective.date_naive())?;let original=arr(&plan["events"]).into_iter().find(|e|e["id"]==active["id"]).ok_or_else(||Error::conflict("当前没有可暂停的已安排活动"))?;let mut boundary=parse(strv(&plan["bedtime"]))?;for e in arr(&plan["events"]){let start=parse(strv(&e["start"]))?;if start>effective&&!["activity","rest"].contains(&strv(&e["action"])){boundary=boundary.min(start);}}let remaining=parse(strv(&original["end"]))?-effective;let end=effective+Duration::minutes(minutes);let resume_end=end+remaining;if resume_end>boundary{return Err(Error::conflict("这段时间不足以安排临时活动并接续原活动；请缩短时长"));}let total=active.get("total_seconds").map(fv).unwrap_or((parse(strv(&original["end"]))?-parse(strv(&original["start"]))?).num_seconds() as f64);let elapsed=fv(&active["elapsed_before"])+(effective-parse(strv(&original["start"]))?).num_seconds() as f64;let mut resume=original.clone();resume["id"]=json!(format!("{}:resume:{id}",strv(&original["id"])));resume["start"]=json!(ts(end));resume["end"]=json!(ts(resume_end));resume["elapsed_before"]=json!(elapsed);resume["total_seconds"]=json!(total);let mut prefix=original.clone();prefix["end"]=json!(ts(effective));prefix["action"]=json!("paused");prefix["interrupted"]=json!(true);let override_=json!({"id":format!("override:{id}"),"name":name,"start":ts(effective),"end":ts(end),"action":"activity","location":active["location"],"items":[],"temporary":true});let mut future=vec![];for mut e in arr(&plan["events"]){if e["id"]==original["id"]{future.push(prefix.clone());}else if parse(strv(&e["end"]))?<=effective||parse(strv(&e["start"]))?>=resume_end{future.push(e);}else if parse(strv(&e["end"]))?>resume_end{e["start"]=json!(ts(resume_end));future.push(e);}}future.extend([override_.clone(),resume]);future.sort_by_key(|e|strv(&e["start"]).to_string());plan["events"]=json!(future);d.execute("UPDATE plans SET body=? WHERE day=?",params![plan.to_string(),plan["date"].as_str()])?;s["paused"]=json!({"name":active["name"],"progress":active["progress"],"resume_at":ts(end)});s["override"]=override_;},
        _=>{if !s["override"].is_null(){let mut p=self.plan(d,&s,effective.date_naive())?;let mut events=arr(&p["events"]);let oi=events.iter().position(|e|e["id"]==s["override"]["id"]).ok_or_else(||Error::invalid("缺少临时活动"))?;let ri=events.iter().position(|e|e.get("elapsed_before").is_some()&&e["start"]==events[oi]["end"]).ok_or_else(||Error::invalid("缺少接续活动"))?;let duration=parse(strv(&events[ri]["end"]))?-parse(strv(&events[ri]["start"]))?;events[oi]["end"]=json!(ts(effective));events[ri]["start"]=json!(ts(effective));events[ri]["end"]=json!(ts(effective+duration));events.sort_by_key(|e|strv(&e["start"]).to_string());p["events"]=json!(events);d.execute("UPDATE plans SET body=? WHERE day=?",params![p.to_string(),p["date"].as_str()])?;}s["override"]=Value::Null;s["paused"]=Value::Null;}}
        let mut detail=p.clone();detail.as_object_mut().unwrap().remove("request_id");self.log(d,&format!("command:{id}"),effective,"command",&detail)?;self.save(d,&s)?;let result=json!({"ok":true,"request_id":id,"revision":s["revision"],"effective_at":ts(effective)});d.execute("INSERT INTO commands VALUES(?,?,?)",params![id,digest,result.to_string()])?;Ok(result)
    })
    }
    pub fn eval(&self, r: &Value) -> Result<Value> {
        let t = if let Some(s) = r["at"].as_str() {
            parse(s)?
        } else {
            now()
        };
        match strv(&r["op"]) {
            "rng" => {
                let mut g = Rng::new(strv(&r["seed"]), strv(&r["label"]));
                let bits: Vec<u32> = (0..10).map(|_| g.bits()).collect();
                let units: Vec<f64> = (0..10).map(|_| g.unit()).collect();
                let choices: Vec<usize> = (0..20).map(|_| g.choice(7)).collect();
                let normal: Vec<i64> = (0..r["count"].as_u64().unwrap_or(20).min(20000))
                    .map(|_| g.normal(0., 10., -40, 40))
                    .collect();
                Ok(json!({"bits":bits,"units":units,"choices":choices,"normal":normal}))
            }
            "advance" | "snapshot" => self.advance(t),
            "context" => self.context(t),
            "timeline" => self.timeline(date(strv(&r["date"]))?),
            "inventory" => self.inventory(),
            "events" => self.events(r["limit"].as_i64().unwrap_or(50)),
            "command" => self.command(&r["payload"], t),
            "objects" => self.objects_catalog(
                r["room"].as_str(),
                r["category"].as_str(),
                r["handheld"].as_str(),
            ),
            _ => Err(Error::invalid("未知操作")),
        }
    }
}
/// CPython json.dumps(sort_keys=True, ensure_ascii=False), including separator spaces.
fn python_json(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let sorted: BTreeMap<&String, &Value> = m.iter().collect();
            format!(
                "{{{}}}",
                sorted
                    .iter()
                    .map(|(k, v)| format!(
                        "{}: {}",
                        serde_json::to_string(k).unwrap(),
                        python_json(v)
                    ))
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
        Value::Array(a) => format!(
            "[{}]",
            a.iter().map(python_json).collect::<Vec<_>>().join(", ")
        ),
        Value::Number(n) if n.is_f64() => {
            let repr = format!("{:?}", n.as_f64().unwrap());
            if let Some((m, e)) = repr.split_once('e') {
                format!("{m}e{:+03}", e.parse::<i32>().unwrap())
            } else {
                repr
            }
        }
        _ => v.to_string(),
    }
}

/// One writer, with volatile time/progress between scheduled edges. No SQLite or RNG
/// work is performed for ordinary snapshot/context reads inside a cached interval.
pub struct LiveEngine {
    pub engine: Engine,
    cached: Option<(Value, Value, Time)>,
    served: Option<Time>,
}
impl LiveEngine {
    pub fn new(engine: Engine) -> Self {
        Self {
            engine,
            cached: None,
            served: None,
        }
    }
    pub fn invalidate(&mut self) {
        self.cached = None;
    }
    pub fn snapshot(&mut self, requested: Time) -> Result<Value> {
        let effective = self.served.map(|t| t.max(requested)).unwrap_or(requested);
        if self
            .cached
            .as_ref()
            .map(|(_, _, deadline)| effective >= *deadline)
            .unwrap_or(true)
        {
            self.cached = Some(self.engine.cache_bundle(effective)?);
        }
        let (saved, raw, _) = self.cached.as_ref().unwrap();
        let mut out = saved.clone();
        let t = if saved["time"]["pending"] == true {
            parse(strv(&saved["time"]["local"]))?
        } else {
            effective.max(parse(strv(&saved["time"]["local"]))?)
        };
        self.served = Some(t);
        out["time"]["local"] = json!(ts(t));
        if requested < t {
            out["time"]["warning"] = json!("系统时间回退，保存进度保持不变");
        } else {
            out["time"]["warning"] = Value::Null;
        }
        let start = parse(strv(&raw["start"]))?;
        let duration = raw
            .get("total_seconds")
            .map(fv)
            .unwrap_or((parse(strv(&raw["end"]))? - start).num_seconds() as f64)
            .max(1.);
        let mut activity = raw.clone();
        activity["progress"] = json!(round3(
            ((fv(&raw["elapsed_before"]) + (t - start).num_seconds() as f64) / duration)
                .clamp(0., 1.)
        ));
        self.engine.describe(&mut activity);
        for k in [
            "name",
            "location",
            "items",
            "holding",
            "surroundings",
            "start",
            "end",
            "progress",
        ] {
            out["current"][k] = activity[k].clone();
        }
        if let Some(last) = out["conversation"]["last_interaction"].as_str() {
            let idle = (t - parse(last)?).num_seconds().max(0);
            out["conversation"]["idle_seconds"] = json!(idle);
            out["conversation"]["topic_state"] = json!(if idle >= 1800 {
                "暂时放下"
            } else {
                "未判定"
            });
        }
        Ok(out)
    }
    pub fn deadline(&self) -> Option<Time> {
        self.cached.as_ref().map(|(_, _, d)| *d)
    }
}
pub fn context_from_snapshot(s: &Value) -> Value {
    let c = &s["current"];
    let mut v = json!({"time":s["time"]["local"],"activity":c["name"],"location":c["location"],"progress":c["progress"],"until":c["end"],"holding":c["holding"],"surroundings":c["surroundings"]});
    if !s["condition"].is_null() {
        v["condition"] = json!({"tags":s["condition"]["tags"],"cause":s["condition"]["cause"]});
    }
    if !s["last_meal"].is_null() {
        v["last_meal"] =
            json!({"dishes":s["last_meal"]["dishes"],"status":s["last_meal"]["status"]});
    }
    v
}
