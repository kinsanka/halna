"""Create the initial editable object catalog; run explicitly, never on startup."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build():
    objects = []
    def add(room, category, rows, handheld=False, movable=True, owned=True):
        for object_id, name, placement, appearance, *aliases in rows:
            objects.append(dict(id=object_id, name=name, category=category, room=room,
                                placement=placement, appearance=appearance,
                                handheld=handheld, movable=movable, owned=owned,
                                aliases=aliases))
    add("家里", "家具", [
        ("sofa", "沙发", "客厅靠墙", "米色布艺双人沙发"),
        ("coffee_table", "茶几", "沙发前", "浅木色圆角茶几"),
        ("tv_cabinet", "电视柜", "沙发对面", "浅木色矮柜"),
        ("bookshelf", "书架", "客厅阅读角", "开放式木书架"),
        ("reading_chair", "阅读椅", "书架旁", "带软靠垫的单人椅"),
        ("shoe_cabinet", "鞋柜", "玄关", "白色带柜门鞋柜"),
        ("baby_crib", "婴儿床", "客厅婴儿照料角", "带护栏的小木床"),
        ("baby_changing_table", "换尿布台", "婴儿床旁", "带收纳层的护理台"),
    ], movable=False)
    add("家里", "灯具与装饰", [
        ("reading_lamp", "落地阅读灯", "阅读椅旁", "暖色灯罩"),
        ("living_plant", "绿植", "窗边", "盆栽绿萝与小型观叶植物"),
        ("curtain", "窗帘", "客厅窗前", "浅灰色遮光帘"),
        ("wall_clock", "挂钟", "客厅墙面", "简洁圆形挂钟"),
        ("living_rug", "地毯", "沙发与茶几之间", "浅色短绒地毯"),
    ], movable=False)
    add("家里", "影音与游戏", [
        ("tv", "电视", "电视柜上方", "平板电视"),
        ("speaker", "音箱", "电视柜一角", "小型蓝牙音箱"),
        ("switch", "Switch", "电视柜收纳层", "掌机与底座"),
        ("ps5", "PS5", "电视柜通风侧", "家用游戏主机"),
        ("xbox", "Xbox", "电视柜通风侧", "家用游戏主机"),
    ])
    add("家里", "阅读与随身物品", [
        ("book", "书", "书架", "带书签的当前阅读书籍"),
        ("bookmark", "书签", "当前阅读书页间", "纸质书签"),
        ("story_book", "故事书", "婴儿照料角收纳篮", "适合讲故事的绘本"),
        ("phone", "手机", "茶几充电处", "带素色保护壳的手机"),
        ("switch_controller", "Switch 手柄", "电视柜小收纳盒", "一对 Joy-Con"),
        ("ps5_controller", "PS5 手柄", "电视柜小收纳盒", "无线游戏手柄"),
        ("xbox_controller", "Xbox 手柄", "电视柜小收纳盒", "无线游戏手柄"),
        ("remote", "遥控器", "茶几收纳盒", "电视遥控器"),
        ("shopping_bag", "购物袋", "玄关挂钩", "可折叠布购物袋"),
        ("keys", "钥匙", "玄关钥匙盘", "家门钥匙串"),
        ("tissues", "纸巾", "茶几", "抽取式纸巾"),
    ], handheld=True)
    add("家里", "育儿用品", [
        ("baby_stroller", "婴儿车", "玄关空位", "折叠婴儿推车"),
        ("baby_playmat", "宝宝爬行垫", "婴儿照料角地面", "可擦洗软垫"),
        ("baby_storage", "育儿收纳篮", "护理台下层", "分格布收纳篮"),
    ])
    add("家里", "育儿用品", [
        ("baby_bottle", "奶瓶", "婴儿照料角备用区", "带刻度的奶瓶"),
        ("baby_bib", "围兜", "护理台收纳篮", "柔软小围兜"),
        ("baby_cloth", "宝宝口水巾", "护理台收纳篮", "柔软棉巾"),
        ("diaper", "尿不湿", "护理台收纳篮", "婴儿护理耗材"),
        ("baby_wipes", "湿巾", "护理台收纳篮", "带盖湿巾包"),
        ("baby_rattle", "摇铃", "婴儿床旁玩具篮", "轻巧的小摇铃"),
        ("baby_soft_toy", "布偶", "玩具篮", "柔软小动物布偶"),
    ], handheld=True)
    add("家里", "运动用品", [
        ("yoga_mat", "瑜伽垫", "客厅边柜", "卷起收纳的防滑垫"),
        ("exercise_ring", "健身环", "电视柜运动用品区", "健身游戏用环形控制器"),
        ("dumbbells", "小哑铃", "客厅边柜下层", "一对小重量哑铃"),
        ("sports_towel", "运动毛巾", "运动用品篮", "吸汗棉巾"),
    ], handheld=True)
    add("卧室", "家具", [
        ("bed", "床", "卧室中央", "铺浅色床单的双人床"),
        ("bedside_table", "床头柜", "床侧", "小型木质床头柜"),
        ("wardrobe", "衣柜", "卧室靠墙", "带挂衣区与抽屉的衣柜"),
        ("desk", "书桌", "卧室窗边", "浅木色小书桌"),
        ("desk_chair", "书桌椅", "书桌前", "带软坐垫的椅子"),
    ], movable=False)
    add("卧室", "灯具与寝具", [
        ("bedside_lamp", "床头灯", "床头柜", "暖光小台灯"),
        ("desk_lamp", "书桌灯", "书桌", "可调角度台灯"),
        ("pillow", "枕头", "床头", "浅色枕套"),
        ("quilt", "被子", "床上", "柔软薄被"),
        ("blanket", "薄毯", "床尾", "浅灰色针织毯"),
    ])
    add("卧室", "文具与衣物", [
        ("diary", "日记本", "书桌抽屉", "素色封皮笔记本"),
        ("pen", "笔", "书桌笔筒", "黑色签字笔"),
        ("home_clothes", "家居服", "衣柜日常衣物区", "轮换穿着的家居服", "家居服 1", "家居服 2", "家居服 3", "家居服 4"),
        ("pajamas", "睡衣", "衣柜睡衣区", "柔软棉质睡衣"),
        ("slippers", "拖鞋", "床边", "软底家居拖鞋"),
        ("face_mask", "面膜", "床头柜护理盒", "独立包装面膜"),
    ], handheld=True)
    add("浴室", "家具与设施", [
        ("washbasin", "洗手台", "浴室入口侧", "带台面的洗手盆"),
        ("bathroom_mirror", "镜子", "洗手台上方", "壁挂镜"),
        ("toilet", "马桶", "浴室内侧", "白色坐便器"),
        ("shower", "花洒", "淋浴区", "手持与固定淋浴花洒"),
        ("bathtub", "浴缸", "浴室泡澡区", "简洁白色浴缸"),
        ("towel_rack", "毛巾架", "洗手台旁", "壁挂毛巾架"),
    ], movable=False)
    add("浴室", "洗漱用品", [
        ("toothbrush", "牙刷", "洗手台牙刷杯", "软毛牙刷"),
        ("toothpaste", "牙膏", "洗手台", "带旋盖牙膏"),
        ("rinse_cup", "漱口杯", "洗手台", "素色漱口杯"),
        ("towel", "毛巾", "毛巾架", "干净的洗脸毛巾"),
        ("bath_towel", "浴巾", "浴室储物架", "大号柔软浴巾"),
        ("body_wash", "沐浴露", "淋浴区置物架", "按压式沐浴露"),
        ("shampoo", "洗发水", "淋浴区置物架", "按压式洗发水"),
        ("hairdryer", "吹风机", "洗手台下方收纳格", "家用吹风机"),
        ("comb", "梳子", "洗手台收纳盒", "宽齿梳"),
    ], handheld=True)
    add("厨房", "家电与设施", [
        ("stove", "灶台", "料理台", "双灶料理区"),
        ("fridge", "冰箱", "厨房靠门处", "带冷藏与冷冻区的冰箱"),
        ("sink", "水槽", "厨房清洗区", "不锈钢水槽"),
        ("kitchen_counter", "料理台", "灶台旁", "留出备菜空间的台面"),
        ("rice_cooker", "电饭煲", "厨房家电区", "家用电饭煲"),
        ("oven", "烤箱", "厨房家电区", "小型家用烤箱"),
        ("coffee_grinder", "磨豆机", "咖啡角", "小型电动磨豆机"),
        ("coffee_maker", "咖啡壶", "咖啡角", "家用煮咖啡壶"),
        ("food_blender", "辅食搅拌机", "辅食准备区", "小型搅拌设备"),
        ("kettle", "电热水壶", "厨房家电区", "带底座的电热水壶"),
    ], movable=False)
    add("厨房", "厨具与餐具", [
        ("pan", "锅", "灶台与锅具架", "家用炒锅"),
        ("soup_pot", "汤锅", "锅具架", "带盖汤锅"),
        ("knife", "菜刀", "刀具架", "日常切菜用刀"),
        ("cutting_board", "砧板", "料理台", "可清洗砧板"),
        ("spatula", "锅铲", "厨具挂杆", "炒菜用锅铲"),
        ("ladle", "汤勺", "厨具挂杆", "长柄汤勺"),
        ("bowl", "碗", "餐具柜", "素色饭碗", "餐具"),
        ("plate", "盘子", "餐具柜", "浅口家用餐盘"),
        ("chopsticks", "筷子", "餐具抽屉", "日常餐筷"),
        ("spoon", "勺子", "餐具抽屉", "小号餐勺"),
        ("water_cup", "水杯", "厨房杯具架", "透明玻璃杯", "杯子"),
        ("coffee_cup", "咖啡杯", "咖啡角", "带把手的陶瓷杯"),
        ("coffee_beans", "咖啡豆", "咖啡角密封罐", "密封保存的咖啡豆"),
        ("baby_bowl", "辅食碗", "辅食用品柜", "小号辅食碗"),
        ("baby_spoon", "辅食勺", "辅食用品柜", "小号软头勺"),
        ("mixing_bowl", "搅拌碗", "烘焙用品柜", "大号搅拌碗"),
        ("whisk", "打蛋器", "烘焙用品柜", "手动打蛋器"),
        ("baking_tray", "烤盘", "烤箱旁", "矩形烤盘"),
        ("kitchen_cloth", "厨房抹布", "水槽旁挂钩", "擦台面用布巾"),
        ("dish_sponge", "洗碗海绵", "水槽沥水架", "洗碗用软海绵"),
        ("dish_soap", "洗洁精", "水槽旁", "按压式洗洁精"),
    ], handheld=True)
    add("餐桌", "家具", [
        ("dining_table", "餐桌", "餐厅中央", "浅木色家用餐桌"),
        ("dining_chair", "椅子", "餐桌旁", "带靠背的餐椅"),
        ("baby_highchair", "宝宝餐椅", "餐桌侧边", "带安全带的儿童餐椅"),
    ], movable=False)
    add("餐桌", "餐桌用品", [
        ("placemat", "餐垫", "餐桌上", "可擦洗餐垫"),
        ("coaster", "杯垫", "餐桌上", "软木杯垫"),
    ], handheld=True)
    add("阳台", "家电与设施", [
        ("washing_machine", "洗衣机", "阳台洗衣区", "家用滚筒洗衣机"),
        ("drying_rack", "晾衣架", "阳台上方", "可升降晾衣杆"),
        ("plant_shelf", "花架", "阳台窗边", "多层小花架"),
    ], movable=False)
    add("阳台", "洗衣与园艺", [
        ("laundry_basket", "洗衣篮", "洗衣机旁", "带提手的洗衣篮"),
        ("laundry_detergent", "洗衣液", "洗衣区置物架", "带量杯盖的洗衣液"),
        ("hanger", "衣架", "晾衣杆与收纳盒", "家用衣架"),
        ("clothes_pegs", "晾衣夹", "洗衣区小盒", "小号衣夹"),
        ("dirty_clothes", "待洗衣物", "洗衣篮", "数量与状态由衣物记录决定"),
        ("drying_clothes", "晾晒的衣服", "晾衣杆", "仅洗晾流程中使用的衣物组"),
        ("watering_can", "水壶", "花架下层", "长嘴浇花壶"),
        ("small_trowel", "小花铲", "园艺用品盒", "手持小铲"),
    ], handheld=True)
    add("阳台", "植物与装饰", [
        ("balcony_plant", "阳台盆栽", "花架", "几盆易养的观叶植物"),
    ])
    add("家里", "清洁与收纳", [
        ("broom", "扫把", "玄关清洁柜", "家用软毛扫把"),
        ("mop", "拖把", "玄关清洁柜", "平板拖把", "清洁工具"),
        ("dustpan", "簸箕", "玄关清洁柜", "带长柄簸箕"),
        ("cleaning_cloth", "抹布", "清洁柜", "擦拭家具用布巾"),
    ], handheld=True)
    add("家里", "清洁与收纳", [
        ("vacuum", "吸尘器", "清洁柜", "家用吸尘器"),
        ("storage_box", "收纳盒", "客厅边柜", "带盖日用品收纳盒"),
        ("waste_bin", "垃圾桶", "客厅边柜旁", "带盖垃圾桶"),
    ])
    add("超市", "公共设施", [
        ("store_shelf", "货架", "卖场通道两侧", "食品与日用品货架"),
        ("store_checkout", "收银台", "超市出口", "结账柜台"),
        ("store_fridge", "冷藏柜", "生鲜与饮品区", "带透明门的冷藏柜"),
    ], movable=False, owned=False)
    add("超市", "公共用品", [
        ("store_basket", "购物篮", "超市入口", "带提手购物篮"),
    ], handheld=True, owned=False)
    add("公园", "公共设施", [
        ("park_path", "步道", "公园绿地间", "平整的步行小路"),
        ("park_bench", "长椅", "步道旁", "户外休息长椅"),
        ("park_trees", "树木", "步道两侧", "有树荫的绿植带"),
        ("park_lawn", "草地", "公园开阔处", "低矮的绿草坪"),
    ], movable=False, owned=False)
    rooms = {
        "家里": {"label": "客厅与玄关", "anchors": ["sofa", "coffee_table", "living_plant"]},
        "卧室": {"label": "卧室与书桌", "anchors": ["bed", "bedside_lamp", "bedside_table"]},
        "浴室": {"label": "浴室", "anchors": ["washbasin", "bathroom_mirror", "towel_rack"]},
        "厨房": {"label": "厨房与咖啡角", "anchors": ["kitchen_counter", "stove", "fridge"]},
        "餐桌": {"label": "餐厅", "anchors": ["dining_table", "dining_chair", "placemat"]},
        "阳台": {"label": "阳台与洗衣区", "anchors": ["drying_rack", "washing_machine", "balcony_plant"]},
        "超市": {"label": "超市", "anchors": ["store_shelf", "store_fridge", "store_checkout"]},
        "公园": {"label": "公园", "anchors": ["park_path", "park_bench", "park_trees"]},
    }
    profiles = {}
    def profile(names, used=(), nearby=(), phases=()):
        for name in names.split("|"):
            profiles[name] = {"used": list(used), "nearby": list(nearby),
                              "phases": [{"until": until, "holding": held} for until, held in phases]}
    profile("睡觉|午睡", ["bed", "pillow", "quilt"], ["pillow", "quilt"])
    profile("起床洗漱", ["toothbrush", "toothpaste", "rinse_cup", "towel"], ["washbasin"], [(0.6, ["toothbrush"]), (1, ["towel"])])
    profile("看看宝宝|给宝宝听音乐", ["baby_crib", "speaker"], ["baby_crib", "baby_soft_toy"])
    profile("给宝宝喂奶", ["baby_bottle", "baby_bib", "baby_cloth"], ["baby_crib", "baby_bib"], [(1, ["baby_bottle"])])
    profile("换衣服|换睡衣", [], ["wardrobe"])
    profile("准备早餐|准备午餐|准备晚餐", ["knife", "cutting_board", "pan", "spatula", "rice_cooker"], ["cutting_board", "pan"], [(0.35, ["knife"]), (0.85, ["spatula"]), (1, ["plate"])])
    profile("吃早餐|吃午餐|吃晚餐", ["bowl", "chopsticks", "plate"], ["bowl", "plate"], [(1, ["chopsticks", "bowl"])])
    profile("饭后喝饮品|喝水", ["water_cup"], [], [(1, ["water_cup"])])
    profile("收拾餐具", ["bowl", "dish_sponge", "dish_soap"], ["sink", "dish_soap"], [(1, ["bowl", "dish_sponge"])])
    profile("洗衣服", ["washing_machine", "dirty_clothes", "laundry_detergent"], ["laundry_basket", "washing_machine"], [(0.2, ["dirty_clothes"]), (1, [])])
    profile("晾衣服", ["hanger", "clothes_pegs", "drying_clothes"], ["drying_rack"], [(1, ["hanger", "clothes_pegs"])])
    profile("收衣服", ["drying_clothes", "hanger"], ["drying_rack"], [(1, ["drying_clothes"])])
    profile("打扫卫生", ["broom", "mop", "cleaning_cloth"], [], [(0.35, ["broom"]), (0.75, ["mop"]), (1, ["cleaning_cloth"])])
    profile("给绿植浇水", ["watering_can", "living_plant"], ["living_plant"], [(1, ["watering_can"])])
    profile("磨豆煮咖啡", ["coffee_grinder", "coffee_maker", "coffee_beans", "coffee_cup"], ["coffee_grinder", "coffee_maker"], [(0.3, ["coffee_beans"]), (0.7, []), (1, ["coffee_cup"])])
    profile("看书", ["book", "bookmark"], ["bookshelf", "reading_chair"], [(1, ["book"])])
    profile("写日记", ["diary", "pen"], ["desk", "desk_lamp"], [(1, ["pen", "diary"])])
    profile("给宝宝讲故事", ["story_book"], ["baby_crib"], [(1, ["story_book"])])
    profile("看电影|看剧|看综艺", ["tv", "remote"], ["tv", "sofa"], [(0.1, ["remote"]), (1, [])])
    for platform in ["Switch", "PS5", "Xbox"]:
        controller = {"Switch": "switch_controller", "PS5": "ps5_controller", "Xbox": "xbox_controller"}[platform]
        profile("玩 "+platform, [platform.lower(), controller], ["tv"], [(1, [controller])])
    profile("刷手机", ["phone"], ["sofa"], [(1, ["phone"])])
    profile("冥想|瑜伽|有氧运动", ["yoga_mat", "sports_towel"], ["yoga_mat"])
    profile("健身环运动", ["exercise_ring", "switch", "tv"], ["tv", "yoga_mat"], [(1, ["exercise_ring"])])
    profile("泡澡|洗澡", ["bath_towel", "body_wash"], ["bathtub", "shower"], [(0.9, []), (1, ["bath_towel"])])
    profile("敷面膜", ["face_mask"], ["sofa"], [(0.15, ["face_mask"]), (1, [])])
    profile("给宝宝做辅食", ["food_blender", "baby_bowl", "baby_spoon"], ["food_blender", "baby_bowl"], [(0.5, []), (1, ["baby_bowl", "baby_spoon"])])
    profile("烘焙", ["oven", "mixing_bowl", "whisk", "baking_tray"], ["oven", "mixing_bowl"], [(0.5, ["whisk"]), (0.7, ["baking_tray"]), (1, [])])
    profile("带宝宝去公园|带宝宝去公园晒太阳", ["baby_stroller", "baby_cloth"], ["baby_stroller"], [(1, [])])
    profile("去超市看看|去超市补货|去超市补食材", ["shopping_bag", "keys"], ["store_basket"], [(1, ["shopping_bag"])])
    profile("查看库存|查看食材|查看库存，需要时去超市补货|查看食材，需要时去超市补货", [], ["fridge"])
    for room, names in {
        "厨房": "磨豆煮咖啡|给宝宝做辅食|烘焙|收拾餐具",
        "阳台": "洗衣服|晾衣服|收衣服",
        "卧室": "写日记|睡觉|午睡|换衣服|换睡衣",
        "浴室": "起床洗漱|洗澡|泡澡",
    }.items():
        for name in names.split("|"):
            profiles[name]["location"] = room
    doc = {"version": 1, "description": "可编辑的默认物品与摆放目录；不代表真实购买或实时物品位置。", "limits": {"holding": 2, "surroundings": 5},
           "objects": objects, "rooms": rooms, "activities": profiles}
    (ROOT/"data/objects.json").write_text(json.dumps(doc, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(f"物品库已生成：{len(objects)}件物品，{len(rooms)}个空间，{len(profiles)}种活动。")


if __name__ == "__main__":
    build()
