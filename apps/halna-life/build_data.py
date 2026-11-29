"""One-time import of a compatible meal plan; the normal sampler is already bundled."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build(source):
    raw = Path(source).read_text(encoding="utf-8-sig").split("一、鸡蛋类",1)[1].split("居住方面",1)[0]
    recipes, baby = [], []
    target = recipes
    for line in raw.splitlines():
        if "辅食菜单" in line:
            target = baby
        match = re.match(r"\s*\d+\.\s*(.+?)（(.+?)）", line)
        if not match:
            continue
        name, expression = match.groups()
        parts = re.split(r"[,，]", expression, maxsplit=1)[0].split("+")
        alternatives = [p.split("/") for p in parts]
        import itertools
        for variant in itertools.product(*alternatives):
            target.append({"name": name if len(list(itertools.product(*alternatives))) == 1 else name+"（"+"、".join(variant)+"）", "ingredients": list(variant)})
    veg = ["西红柿","土豆","豆角","西兰花","生菜","黄瓜","茄子","蘑菇","胡萝卜"]
    proteins = ["牛肉","猪肉","鸡肉","鸡蛋"]
    ingredients = [{"name":n,"group":"vegetable","rotation_days":4} for n in veg]
    ingredients += [{"name":n,"group":"protein","rotation_days":7 if n=="鸡蛋" else 3} for n in proteins]
    ingredients += [{"name":"葱","group":"seasoning","rotation_days":7}]
    names = {i["name"] for i in ingredients}
    unknown={n for r in recipes+baby for n in r["ingredients"] if n not in names}
    assert not unknown, f"存在未识别食材: {unknown}"
    assert len(recipes)==121 and len(baby)==20, (len(recipes),len(baby))
    def activity(name, minutes, items=None, action="activity", location="家里", weight=1):
        return dict(name=name,minutes=minutes,items=items or [],action=action,location=location,weight=weight)
    a = activity
    activities = {
        "morning":[a("去超市看看",35,action="shopping",location="超市"),a("打扫卫生",25,["清洁工具"]),a("洗衣服、晾衣服",45,action="wash"),a("带宝宝去公园晒太阳",40,["婴儿车"],action="baby",location="公园"),a("给绿植浇水",10,["水壶"]),a("磨豆煮咖啡",20,["咖啡豆","咖啡杯"]),a("看书",40,["书"],weight=1)],
        "afternoon":[a("午睡",40,action="rest",location="卧室"),a("打扫卫生",25,["清洁工具"]),a("冥想",25,action="rest"),a("瑜伽",35,["瑜伽垫"]),a("看看宝宝",15,action="baby"),a("给宝宝听音乐",25,["音箱"],action="baby"),a("看电影",90,["电视"]),a("看书",40,["书"],weight=1),a("有氧运动",30),a("玩 Switch",35,["Switch"]),a("玩 PS5",40,["PS5"]),a("玩 Xbox",40,["Xbox"])],
        "evening":[a("带宝宝去公园",40,["婴儿车"],action="baby",location="公园"),a("给宝宝做辅食",15,["辅食碗"],action="baby_food",location="厨房"),a("看书",35,["书"],weight=1),a("烘焙",40,["烤箱"]),a("收衣服",10,["晾晒的衣服"],action="collect",location="阳台"),a("刷手机",20,["手机"]),a("健身环运动",30,["健身环"]),a("泡澡",30,action="rest",location="浴室")],
        "night":[a("敷面膜",20,["面膜"],action="rest"),a("给宝宝讲故事",20,["故事书"],action="baby"),a("看书",40,["书"],weight=1),a("写日记",20,["日记本"]),a("看剧",40,["电视"]),a("看综艺",40,["电视"])]
    }
    config={"seed":"halna-life-program-v1","basket_target":20,"onion_minimum":6,"food_restock_remaining":2,
            "rice_per_meal_g":500,"rice_measure":"dry","cooked_to_dry_ratio":2.5,"rice_purchase_g":15000,
            "drink_per_meal_ml":300,"drink_purchase_ml":2000,"drink_purchase_scope":"total",
            "catchup_days":31,"wake_minute":450,"lunch_minute":750,"dinner_minute":1140,"bedtime_minute":1410,
            "weights":{"葱":30.18,"土豆":7.93,"西红柿":7.42,"鸡蛋":7.16,"猪肉":6.91,"蘑菇":6.39,"胡萝卜":6.39,"鸡肉":5.37,"牛肉":4.60,"豆角":4.09,"茄子":3.84,"西兰花":3.32,"黄瓜":3.32,"生菜":3.07}}
    data=ROOT/"data";data.mkdir(exist_ok=True)
    rooms={"家里":["沙发","绿植"],"浴室":["洗手台","镜子"],"卧室":["床","床头灯"],"厨房":["灶台","冰箱"],"餐桌":["餐桌","椅子"],"阳台":["晾衣架","绿植"],"超市":["货架","购物篮"],"公园":["步道","长椅"]}
    (data/"catalog.json").write_text(json.dumps({"ingredients":ingredients,"drinks":["牛奶","酸奶","豆浆","果汁"],"recipes":recipes,"baby_food":baby,"activities":activities,"rooms":rooms},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    (data/"config.json").write_text(json.dumps(config,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(f"已导入 {len(recipes)} 个菜谱组合、{len(baby)} 个辅食，原始119道菜中的混合肉类展开为3种组合。")


if __name__=="__main__":
    import argparse
    parser = argparse.ArgumentParser(description="从兼容的原始菜单导入默认菜谱和配置（会覆盖现有配置）")
    parser.add_argument("source", type=Path, help="包含菜谱与辅食菜单的 UTF-8 Markdown 文件")
    build(parser.parse_args().source)
