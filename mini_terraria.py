import pygame, sys, os, random, math, json, array, socket, threading, struct, time, zlib, wave
from collections import deque

try:
    import numpy as _np  # для канваса большой карты; если нет — медленный фолбэк
except ImportError:
    _np = None

NET_PORT = 25565
NET_HEADER = struct.Struct('!I')  # длина сообщения

def _ip_kind(ip):
    """Тип адреса: radmin / hamachi / zerotier-ish / lan."""
    if not ip or ip.startswith('127.'):
        return 'loopback'
    parts = ip.split('.')
    if len(parts) != 4:
        return 'other'
    try:
        a, b = int(parts[0]), int(parts[1])
    except ValueError:
        return 'other'
    # Radmin VPN обычно выдаёт 26.x.x.x
    if a == 26:
        return 'radmin'
    # Hamachi — 25.x.x.x
    if a == 25:
        return 'hamachi'
    # ZeroTier часто 10.147.x / 10.242.x и др. — помечаем как vpn
    if a == 10 and b in (147, 242, 244, 243):
        return 'zerotier'
    if a == 10 or a == 172 and 16 <= b <= 31 or a == 192 and b == 168:
        return 'lan'
    return 'other'

def _get_local_ips():
    """Все локальные IPv4 (без loopback), с приоритетом VPN (Radmin)."""
    ips = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        # перебор интерфейсов через UDP-трюк + hostname недостаточно — добавим getaddrinfo AI_ADDRCONFIG
        for info in socket.getaddrinfo(None, 0, socket.AF_INET, socket.SOCK_DGRAM):
            ip = info[4][0]
            if ip and not ip.startswith('127.') and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith('127.') and ip not in ips:
            ips.append(ip)
    except Exception:
        pass
    if not ips:
        return ['127.0.0.1']
    # приоритет: radmin > hamachi > zerotier > lan > other
    order = {'radmin': 0, 'hamachi': 1, 'zerotier': 2, 'lan': 3, 'other': 4, 'loopback': 5}
    ips.sort(key=lambda x: order.get(_ip_kind(x), 9))
    return ips

def _get_radmin_ip():
    """IP Radmin VPN (26.x), если сеть включена."""
    for ip in _get_local_ips():
        if _ip_kind(ip) == 'radmin':
            return ip
    return None

pygame.init()
try:
    pygame.mixer.pre_init(22050, -16, 1, 512)
    pygame.mixer.init()
    AUDIO_OK = True
except Exception:
    AUDIO_OK = False

WIDTH, HEIGHT = 1200, 800
FPS = 120
TICK_RATE = 60  # фиксированная частота тиков игры — скорость не зависит от FPS
                # (60 Гц: на слабых машинах и огромных мирах без спирали замедления)
TILE = 24  # блок 24px: игрок ~3 блока высотой, как в Террарии
WORLD_W, WORLD_H = 1200, 380  # мир заметно больше (в тайлах)
GRAVITY = 0.6
JUMP_POWER = 11
MOVE_SPEED = 4
REACH = 6 * TILE
DAY_LENGTH = 60 * 180 * 2
AUTOSAVE_INTERVAL = 60 * 120  # 2 минуты при 60 Гц

WORLD_SIZES = {
    'small':  (700, 280),
    'medium': (1200, 380),
    'large':  (1800, 520),
    'huge':   (2600, 700),
}

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAVE_FILE = os.path.join(BASE_DIR, 'savegame.json')
SETTINGS_FILE = os.path.join(BASE_DIR, 'settings.json')
SLOT_FILES = [
    os.path.join(BASE_DIR, 'savegame_1.json'),
    os.path.join(BASE_DIR, 'savegame_2.json'),
    os.path.join(BASE_DIR, 'savegame_3.json'),
]
LEADERBOARD_FILE = os.path.join(BASE_DIR, 'leaderboard.json')
BACKUP_DIR = os.path.join(BASE_DIR, 'cloud_backup')  # «облако»: ротационные копии миров
BACKUP_KEEP = 5                                      # сколько последних бэкапов хранить

WHITE=(255,255,255); BLACK=(0,0,0); RED=(220,40,40); GREEN=(60,200,60)
BLUE=(60,120,255); YELLOW=(255,220,40); PURPLE=(170,60,200); CYAN=(100,220,255)
ORANGE=(255,150,40); GRAY=(140,140,140); BROWN=(120,80,40)


# ==================== ПОЛНЫЙ ЦИКЛ ДНЯ И НОЧИ ====================
def _mix(c1, c2, t):
    """Линейное смешение цветов, t∈[0,1]."""
    return tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))

def _nightness(f):
    """Плавная «нощность» 0..1: день < 0.48, закат 0.48–0.58, ночь 0.58–0.90,
    рассвет 0.90–1.00. Геймплейная is_night (спавн мобов) остаётся прежней."""
    if f < 0.48: return 0.0
    if f < 0.58: return (f - 0.48) / 0.10
    if f < 0.90: return 1.0
    return max(0.0, 1.0 - (f - 0.90) / 0.10)

_SKY_KEYS = [  # (доля суток, верх неба, горизонт)
    (0.00, (100, 170, 240), (200, 220, 240)),
    (0.44, (100, 170, 240), (200, 220, 240)),
    (0.53, (255, 150, 90),  (255, 190, 120)),   # закат
    (0.60, (12, 16, 44),    (30, 34, 66)),      # ночь
    (0.90, (12, 16, 44),    (30, 34, 66)),
    (0.96, (170, 110, 150), (255, 170, 110)),   # рассвет
    (1.00, (100, 170, 240), (200, 220, 240)),
]

def _sky_palette(f):
    """Цвета неба (верх, горизонт) для момента суток f∈[0,1)."""
    for i in range(len(_SKY_KEYS) - 1):
        f0, s0, h0 = _SKY_KEYS[i]
        f1, s1, h1 = _SKY_KEYS[i + 1]
        if f0 <= f <= f1:
            t = (f - f0) / max(1e-6, f1 - f0)
            return _mix(s0, s1, t), _mix(h0, h1, t)
    return _SKY_KEYS[0][1], _SKY_KEYS[0][2]

# Палитры заднего плана по биомам: (дальние горы, ближние горы, деревья, облака, тинт неба)
BG_PALETTES = {
    'forest':      ((60, 80, 110), (80, 100, 130), (30, 50, 30), (220, 230, 250), (0, 0, 0)),
    'desert':      ((150, 125, 90), (185, 155, 105), (110, 90, 55), (240, 225, 195), (30, 18, -10)),
    'snow':        ((150, 165, 185), (190, 205, 225), (110, 130, 150), (235, 240, 250), (-10, 0, 10)),
    'jungle':      ((35, 75, 55), (45, 95, 60), (20, 60, 25), (190, 220, 200), (-20, 10, -5)),
    'crimson':     ((105, 45, 55), (135, 55, 65), (70, 25, 30), (215, 170, 175), (25, -15, -10)),
    'swamp':       ((55, 70, 60), (70, 90, 75), (30, 45, 30), (185, 205, 190), (-5, 5, 0)),
    'ocean':       ((60, 100, 150), (85, 130, 175), (40, 70, 95), (215, 240, 252), (0, 0, 0)),
    'underground': ((38, 36, 44), (52, 50, 60), (30, 28, 34), (70, 70, 85), (-28, -28, -22)),
    'dungeon':     ((30, 30, 48), (42, 42, 62), (26, 26, 40), (60, 60, 90), (-25, -25, -20)),
    'hell':        ((70, 15, 15), (95, 25, 18), (55, 10, 10), (110, 40, 35), (30, -35, -45)),
}
_BG_PAL_KEYS = ('far', 'mid', 'tree', 'cloud', 'tint')

def _bg_palette(key):
    return BG_PALETTES.get(key, BG_PALETTES['forest'])

# ==================== ОБУЧАЮЩИЕ ПОДСКАЗКИ ====================
# (текст, условие перехода, таймаут-перескок в кадрах)
TUTORIAL_STEPS = [
    ('Двигайся: WASD / стрелки, прыжок — пробел', 'move', 60 * 12),
    ('Копай блоки левой кнопкой мыши', 'mine', 60 * 20),
    ('Ставь блоки правой кнопкой (выбор — слоты 1..9)', 'place', 60 * 25),
    ('Открой инвентарь и крафт — клавиша E', 'inv', 60 * 20),
    ('Скрафти что-нибудь из дерева или камня', 'craft', 60 * 40),
    ('Ночью темно: скрафти и поставь факел', 'torch', 60 * 40),
    ('Готово! Следи за здоровьем, строй дом и убивай боссов', None, 60 * 8),
]


AIR=0; GRASS=1; DIRT=2; STONE=3; WOOD=4; LEAVES=5; PLANKS=6
SAND=7; SNOW=8; JUNGLE_GRASS=9; CRIMSON_STONE=10; HELL_STONE=11
COAL=12; IRON_ORE=13; GOLD_ORE=14; COPPER_ORE=15; DIAMOND_ORE=16
RUBY_ORE=17; OBSIDIAN=18; CRYSTAL_ORE=19; WORKBENCH=20; FURNACE=21
ANVIL=22; TORCH=23; CHEST=24; MUSHROOM=25; SAPLING=26
WATER=30; LAVA=31; GLASS=32; BRICK=33; BED=34; DOOR=35; LANTERN=36
COBALT_ORE=40; MYTHRIL_ORE=41; ADAMANTITE_ORE=42

WOOD_SWORD=100; STONE_SWORD=101; IRON_SWORD=102; GOLD_SWORD=103
RUBY_SWORD=104; DIAMOND_SWORD=105; OBSIDIAN_SWORD=106
SLIME_SWORD=107; FLESH_SWORD=108; BONE_SWORD=109
SNOW_SWORD=116; JUNGLE_SWORD=117; CRYSTAL_SWORD=118; HELL_SWORD=119
WOOD_PICK=110; STONE_PICK=111; IRON_PICK=112; GOLD_PICK=113
DIAMOND_PICK=114; OBSIDIAN_PICK=115
BOW=120; ARROW=121; STAFF=122; FIRE_BOOK=123; DYNAMITE=124
COPPER_INGOT=130; IRON_INGOT=131; GOLD_INGOT=132
DIAMOND=133; RUBY=134; CRYSTAL_SHARD=135; GEL=136; FIBER=137; BONE=138
HEALTH_POTION=140; MANA_POTION=141; SPEED_POTION=142; STRENGTH_POTION=143
MEAT=144; SKELETRON_SUMMON=150; EYE_SUMMON=151; SLIME_CROWN=152; FLESH_DOLL=153
COPPER_HELM=200; COPPER_CHEST=201; COPPER_LEGS=202
IRON_HELM=203; IRON_CHEST=204; IRON_LEGS=205
GOLD_HELM=206; GOLD_CHEST=207; GOLD_LEGS=208
DIAMOND_HELM=209; DIAMOND_CHEST=210; DIAMOND_LEGS=211
OBSIDIAN_HELM=212; OBSIDIAN_CHEST=213; OBSIDIAN_LEGS=214
HERMES_BOOTS=300; CLOUD_IN_A_BOTTLE=301; MANA_FLOWER=302; NIGHT_VISION=303
PET_SLIME=400; COBALT_BAR=250; MYTHRIL_BAR=251; ADAMANTITE_BAR=252
COPPER_COIN=160; SILVER_COIN=161; GOLD_COIN=162
BUCKET=163; WATER_BUCKET=164; LAVA_BUCKET=165
METEOR_SWORD=166
STAR=167; STAR_STAFF=168
WORM_SUMMON=154; WORM_FANG=308
EYE_TALISMAN=304; BONE_BRACER=305; SLIME_CORE=306; FLESH_FANG=307
DUNGEON_BRICK=37; ICE=27; CACTUS=28; VINE=29; CRIMSON_HEART=38
METEOR=39  # метеоритовая руда: кратер после первого убитого босса
SPIKE=43; JUNGLE_BRICK=44; SANDSTONE=45  # ловушки и стены структур (round12)

# Задний фон (стены)
WALL_NONE=0; WALL_DIRT=1; WALL_STONE=2; WALL_DUNGEON=3; WALL_HELL=4
WALL_COLORS = {
    WALL_DIRT: (86, 58, 38), WALL_STONE: (74, 74, 84),
    WALL_DUNGEON: (42, 52, 96), WALL_HELL: (66, 22, 20),
}
MAX_PLAYERS = 8  # лимит игроков на хосте

BLOCKS = {
    AIR: {'name':'Воздух','color':None,'solid':False,'opaque':False,'hard':0,'drop':AIR},
    GRASS: {'name':'Трава','color':(70,160,60),'solid':True,'opaque':True,'hard':1,'drop':DIRT},
    DIRT: {'name':'Земля','color':(120,80,50),'solid':True,'opaque':True,'hard':1,'drop':DIRT},
    STONE: {'name':'Камень','color':(120,120,130),'solid':True,'opaque':True,'hard':2,'drop':STONE},
    WOOD: {'name':'Дерево','color':(140,95,50),'solid':True,'opaque':True,'hard':1,'drop':WOOD},
    LEAVES: {'name':'Листва','color':(65,185,65),'solid':True,'opaque':False,'hard':1,'drop':FIBER},
    PLANKS: {'name':'Доски','color':(160,120,70),'solid':True,'opaque':True,'hard':1,'drop':PLANKS},
    SAND: {'name':'Песок','color':(220,200,140),'solid':True,'opaque':True,'hard':1,'drop':SAND},
    SNOW: {'name':'Снег','color':(240,240,250),'solid':True,'opaque':True,'hard':1,'drop':SNOW},
    JUNGLE_GRASS: {'name':'Джунгли-трава','color':(50,180,40),'solid':True,'opaque':True,'hard':1,'drop':DIRT},
    CRIMSON_STONE: {'name':'Багровый камень','color':(120,40,60),'solid':True,'opaque':True,'hard':2,'drop':STONE},
    HELL_STONE: {'name':'Адский камень','color':(80,20,20),'solid':True,'opaque':True,'hard':3,'drop':HELL_STONE},
    METEOR: {'name':'Метеорит','color':(96,84,78),'solid':True,'opaque':True,'hard':2,'drop':METEOR},
    COAL: {'name':'Уголь','color':(50,50,50),'solid':True,'opaque':True,'hard':2,'drop':COAL},
    IRON_ORE: {'name':'Железная руда','color':(170,140,110),'solid':True,'opaque':True,'hard':3,'drop':IRON_ORE},
    GOLD_ORE: {'name':'Золотая руда','color':(220,190,60),'solid':True,'opaque':True,'hard':3,'drop':GOLD_ORE},
    COPPER_ORE: {'name':'Медная руда','color':(190,110,60),'solid':True,'opaque':True,'hard':2,'drop':COPPER_ORE},
    DIAMOND_ORE: {'name':'Алмазная руда','color':(140,220,240),'solid':True,'opaque':True,'hard':4,'drop':DIAMOND},
    RUBY_ORE: {'name':'Рубиновая руда','color':(200,50,60),'solid':True,'opaque':True,'hard':4,'drop':RUBY},
    OBSIDIAN: {'name':'Обсидиан','color':(30,10,40),'solid':True,'opaque':True,'hard':5,'drop':OBSIDIAN},
    CRYSTAL_ORE: {'name':'Кристалл','color':(150,100,255),'solid':True,'opaque':False,'hard':3,'drop':CRYSTAL_SHARD},
    WORKBENCH: {'name':'Верстак','color':(120,80,40),'solid':True,'opaque':True,'hard':1,'drop':WORKBENCH},
    FURNACE: {'name':'Печь','color':(90,90,100),'solid':True,'opaque':True,'hard':2,'drop':FURNACE},
    ANVIL: {'name':'Наковальня','color':(80,80,90),'solid':True,'opaque':True,'hard':3,'drop':ANVIL},
    TORCH: {'name':'Факел','color':(255,180,60),'solid':False,'opaque':False,'hard':0,'drop':TORCH},
    CHEST: {'name':'Сундук','color':(150,100,50),'solid':True,'opaque':True,'hard':1,'drop':CHEST},
    MUSHROOM: {'name':'Гриб','color':(200,60,60),'solid':False,'opaque':False,'hard':0,'drop':MUSHROOM},
    ICE: {'name':'Лёд','color':(150,200,240),'solid':True,'opaque':True,'hard':2,'drop':ICE},
    CACTUS: {'name':'Кактус','color':(70,140,60),'solid':True,'opaque':True,'hard':1,'drop':CACTUS},
    VINE: {'name':'Лиана','color':(60,150,70),'solid':False,'opaque':False,'hard':0,'drop':FIBER},
    CRIMSON_HEART: {'name':'Багряное сердце','color':(200,40,60),'solid':True,'opaque':True,'hard':2,'drop':CRIMSON_HEART},
    SAPLING: {'name':'Саженец','color':(80,180,80),'solid':False,'opaque':False,'hard':0,'drop':SAPLING},
    WATER: {'name':'Вода','color':(40,90,200),'solid':False,'opaque':False,'hard':0,'drop':AIR,'liquid':True},
    LAVA: {'name':'Лава','color':(255,100,0),'solid':False,'opaque':False,'hard':0,'drop':AIR,'liquid':True},
    GLASS: {'name':'Стекло','color':(200,220,255),'solid':True,'opaque':False,'hard':1,'drop':GLASS},
    BRICK: {'name':'Кирпич','color':(160,80,60),'solid':True,'opaque':True,'hard':2,'drop':BRICK},
    BED: {'name':'Кровать','color':(180,60,60),'solid':False,'opaque':False,'hard':1,'drop':BED},
    DOOR: {'name':'Дверь','color':(130,90,50),'solid':True,'opaque':False,'hard':1,'drop':DOOR},
    LANTERN: {'name':'Фонарь','color':(255,220,100),'solid':False,'opaque':False,'hard':0,'drop':LANTERN},
    DUNGEON_BRICK: {'name':'Подземельный кирпич','color':(52,62,115),'solid':True,'opaque':True,'hard':3,'drop':DUNGEON_BRICK},
    COBALT_ORE: {'name':'Кобальтовая руда','color':(60,120,220),'solid':True,'opaque':True,'hard':4,'drop':COBALT_BAR},
    MYTHRIL_ORE: {'name':'Митриловая руда','color':(80,200,160),'solid':True,'opaque':True,'hard':5,'drop':MYTHRIL_BAR},
    ADAMANTITE_ORE: {'name':'Адамантитовая руда','color':(220,60,120),'solid':True,'opaque':True,'hard':6,'drop':ADAMANTITE_BAR},
    SPIKE: {'name':'Шипы','color':(170,180,195),'solid':False,'opaque':False,'hard':2,'drop':SPIKE},
    JUNGLE_BRICK: {'name':'Джунглевый кирпич','color':(70,140,80),'solid':True,'opaque':True,'hard':3,'drop':JUNGLE_BRICK},
    SANDSTONE: {'name':'Песчаник','color':(200,175,125),'solid':True,'opaque':True,'hard':2,'drop':SANDSTONE},
}

ITEMS = {
    WOOD_SWORD:{'name':'Деревянный меч','type':'sword','dmg':12,'color':(160,120,70)},
    STONE_SWORD:{'name':'Каменный меч','type':'sword','dmg':18,'color':(150,150,150)},
    IRON_SWORD:{'name':'Железный меч','type':'sword','dmg':28,'color':(200,200,210)},
    GOLD_SWORD:{'name':'Золотой меч','type':'sword','dmg':32,'color':(255,215,0)},
    RUBY_SWORD:{'name':'Рубиновый меч','type':'sword','dmg':40,'color':(220,50,60)},
    DIAMOND_SWORD:{'name':'Алмазный меч','type':'sword','dmg':50,'color':(140,220,255)},
    OBSIDIAN_SWORD:{'name':'Обсидиановый меч','type':'sword','dmg':60,'color':(80,30,100)},
    SLIME_SWORD:{'name':'Слизневый меч','type':'sword','dmg':26,'color':(80,180,255)},
    FLESH_SWORD:{'name':'Мясной меч','type':'sword','dmg':28,'color':(190,60,60)},
    BONE_SWORD:{'name':'Костяной меч','type':'sword','dmg':34,'color':(230,230,210)},
    SNOW_SWORD:{'name':'Ледяной меч','type':'sword','dmg':24,'color':(170,225,255)},
    JUNGLE_SWORD:{'name':'Джунглевый меч','type':'sword','dmg':32,'color':(60,180,70)},
    CRYSTAL_SWORD:{'name':'Кристальный меч','type':'sword','dmg':55,'color':(150,100,255)},
    HELL_SWORD:{'name':'Адский меч','type':'sword','dmg':72,'color':(255,90,30)},
    METEOR_SWORD:{'name':'Метеоритовый меч','type':'sword','dmg':45,'color':(255,150,60)},
    STAR:{'name':'Падающая звезда','type':'mat','color':(255,240,150)},
    STAR_STAFF:{'name':'Звёздный посох','type':'staff','dmg':36,'cost':12,'color':(255,230,120)},
    WOOD_PICK:{'name':'Деревянная кирка','type':'pick','power':2,'color':(160,120,70)},
    STONE_PICK:{'name':'Каменная кирка','type':'pick','power':3,'color':(150,150,150)},
    IRON_PICK:{'name':'Железная кирка','type':'pick','power':5,'color':(200,200,210)},
    GOLD_PICK:{'name':'Золотая кирка','type':'pick','power':5,'color':(255,215,0)},
    DIAMOND_PICK:{'name':'Алмазная кирка','type':'pick','power':7,'color':(140,220,255)},
    OBSIDIAN_PICK:{'name':'Обсидиановая кирка','type':'pick','power':9,'color':(80,30,100)},
    BOW:{'name':'Лук','type':'bow','dmg':15,'color':(140,100,60)},
    ARROW:{'name':'Стрелы','type':'ammo','color':(180,160,120)},
    STAFF:{'name':'Посох маны','type':'staff','dmg':22,'cost':8,'color':(150,80,220)},
    FIRE_BOOK:{'name':'Книга огня','type':'book','dmg':38,'cost':15,'color':(200,60,20)},
    DYNAMITE:{'name':'Динамит','type':'throwable','dmg':80,'color':(200,50,50)},
    COPPER_INGOT:{'name':'Медный слиток','type':'mat','color':(200,130,80)},
    IRON_INGOT:{'name':'Железный слиток','type':'mat','color':(200,200,210)},
    GOLD_INGOT:{'name':'Золотой слиток','type':'mat','color':(255,215,0)},
    DIAMOND:{'name':'Алмаз','type':'mat','color':(140,220,240)},
    RUBY:{'name':'Рубин','type':'mat','color':(220,50,60)},
    CRYSTAL_SHARD:{'name':'Кристалл','type':'mat','color':(150,100,255)},
    GEL:{'name':'Гель','type':'mat','color':(80,140,255)},
    FIBER:{'name':'Волокно','type':'mat','color':(100,180,80)},
    BONE:{'name':'Кость','type':'mat','color':(230,230,210)},
    HEALTH_POTION:{'name':'Зелье лечения','type':'consumable','heal':40,'color':(255,80,80)},
    MANA_POTION:{'name':'Зелье маны','type':'consumable','mana':60,'color':(80,120,255)},
    SPEED_POTION:{'name':'Зелье скорости','type':'consumable','buff':'speed','color':(100,200,255)},
    STRENGTH_POTION:{'name':'Зелье силы','type':'consumable','buff':'strength','color':(255,100,100)},
    MEAT:{'name':'Мясо','type':'consumable','heal':25,'color':(200,100,80)},
    SKELETRON_SUMMON:{'name':'Подозрительный череп','type':'summon','color':(220,220,200)},
    EYE_SUMMON:{'name':'Подозрительный глаз','type':'summon','color':(180,80,180)},
    SLIME_CROWN:{'name':'Корона слизня','type':'summon','color':(100,200,255)},
    FLESH_DOLL:{'name':'Кукла плоти','type':'summon','color':(200,50,50)},
    WORM_SUMMON:{'name':'Пища червя','type':'summon','color':(120,70,130)},
    COPPER_HELM:{'name':'Медный шлем','type':'armor_helm','def':3,'color':(200,130,80),'set':'copper'},
    COPPER_CHEST:{'name':'Медная кольчуга','type':'armor_chest','def':4,'color':(200,130,80),'set':'copper'},
    COPPER_LEGS:{'name':'Медные штаны','type':'armor_legs','def':3,'color':(200,130,80),'set':'copper'},
    IRON_HELM:{'name':'Железный шлем','type':'armor_helm','def':5,'color':(200,200,210),'set':'iron'},
    IRON_CHEST:{'name':'Железная кольчуга','type':'armor_chest','def':6,'color':(200,200,210),'set':'iron'},
    IRON_LEGS:{'name':'Железные штаны','type':'armor_legs','def':5,'color':(200,200,210),'set':'iron'},
    GOLD_HELM:{'name':'Золотой шлем','type':'armor_helm','def':4,'color':(255,215,0),'set':'gold'},
    GOLD_CHEST:{'name':'Золотая кольчуга','type':'armor_chest','def':5,'color':(255,215,0),'set':'gold'},
    GOLD_LEGS:{'name':'Золотые штаны','type':'armor_legs','def':4,'color':(255,215,0),'set':'gold'},
    DIAMOND_HELM:{'name':'Алмазный шлем','type':'armor_helm','def':8,'color':(140,220,255),'set':'diamond'},
    DIAMOND_CHEST:{'name':'Алмазная кольчуга','type':'armor_chest','def':10,'color':(140,220,255),'set':'diamond'},
    DIAMOND_LEGS:{'name':'Алмазные штаны','type':'armor_legs','def':8,'color':(140,220,255),'set':'diamond'},
    OBSIDIAN_HELM:{'name':'Обсидиановый шлем','type':'armor_helm','def':10,'color':(80,30,100),'set':'obsidian'},
    OBSIDIAN_CHEST:{'name':'Обсидиановая кольчуга','type':'armor_chest','def':12,'color':(80,30,100),'set':'obsidian'},
    OBSIDIAN_LEGS:{'name':'Обсидиановые штаны','type':'armor_legs','def':10,'color':(80,30,100),'set':'obsidian'},
    HERMES_BOOTS:{'name':'Боты Гермеса','type':'acc','effect':'speed','color':(200,200,200)},
    CLOUD_IN_A_BOTTLE:{'name':'Облако в бутылке','type':'acc','effect':'doublejump','color':(220,220,255)},
    MANA_FLOWER:{'name':'Цветок маны','type':'acc','effect':'mana_regen','color':(100,150,255)},
    NIGHT_VISION:{'name':'Ночное зрение','type':'acc','effect':'nightvision','color':(100,200,100)},
    PET_SLIME:{'name':'Питомец-слизень','type':'pet','color':(100,200,255)},
    COPPER_COIN:{'name':'Медная монета','type':'coin','value':1,'color':(205,135,80)},
    SILVER_COIN:{'name':'Серебряная монета','type':'coin','value':10,'color':(215,220,230)},
    GOLD_COIN:{'name':'Золотая монета','type':'coin','value':100,'color':(255,215,0)},
    BUCKET:{'name':'Ведро','type':'bucket','fill':None,'color':(185,185,195)},
    WATER_BUCKET:{'name':'Ведро воды','type':'bucket','fill':'water','color':(70,120,230)},
    LAVA_BUCKET:{'name':'Ведро лавы','type':'bucket','fill':'lava','color':(255,120,40)},
    EYE_TALISMAN:{'name':'Талисман взгляда','type':'acc','effect':'regen','color':(220,80,200)},
    BONE_BRACER:{'name':'Костяной браслет','type':'acc','effect':'jump','color':(235,235,215)},
    SLIME_CORE:{'name':'Слизневое ядро','type':'acc','effect':'dmg','color':(90,210,255)},
    FLESH_FANG:{'name':'Клык плоти','type':'acc','effect':'shield','color':(210,55,55)},
    WORM_FANG:{'name':'Жвалы червя','type':'acc','effect':'dmg','color':(200,90,140)},
    COBALT_BAR:{'name':'Кобальтовый слиток','type':'mat','color':(60,120,220)},
    MYTHRIL_BAR:{'name':'Митриловый слиток','type':'mat','color':(80,200,160)},
    ADAMANTITE_BAR:{'name':'Адамантитовый слиток','type':'mat','color':(220,60,120)},
}

SET_BONUSES = {
    'copper':{'name':'Скорость','speed':1.15},
    'iron':{'name':'Здоровье','maxhp':20},
    'gold':{'name':'Удача','luck':True},
    'diamond':{'name':'Сила','dmg_mult':1.15},
    'obsidian':{'name':'Лава-иммунитет','lava_immune':True},
}

# ==================== ТУЛТИПЫ ПРЕДМЕТОВ ====================
ACC_EFFECTS_RU = {
    'speed': 'ускоряет бег',
    'doublejump': 'двойной прыжок',
    'mana_regen': 'быстрая реген маны',
    'nightvision': 'ночное зрение',
    'regen': 'медленно лечит',
    'jump': 'выше прыжок',
    'dmg': 'повышает урон',
    'shield': 'щит: поглощает 6 урона',
}
SUMMON_BOSS_RU = {
    EYE_SUMMON: 'Глаз Ктулху',
    SKELETRON_SUMMON: 'Скелетрон',
    SLIME_CROWN: 'Король слизней',
    FLESH_DOLL: 'Стенка Плоти',
    WORM_SUMMON: 'Пожирателя миров',
}
ARMOR_KIND_RU = {'helm': 'шлем', 'chest': 'кольчуга', 'legs': 'штаны'}

def item_tooltip(iid):
    """Тултип предмета: (название, [строки], цвет рамки)."""
    if iid in ITEMS:
        info = ITEMS[iid]
        t = info.get('type')
        lines = []
        col = (255, 230, 150)
        if t == 'sword':
            lines.append(f'Меч · урон {info.get("dmg", 0)}')
        elif t == 'pick':
            lines.append(f'Кирка · мощность {info.get("power", 0)}')
        elif t == 'bow':
            lines.append(f'Лук · урон {info.get("dmg", 0)} (нужны стрелы)')
        elif t in ('staff', 'book'):
            lines.append(f'Магия · урон {info.get("dmg", 0)}, мана {info.get("cost", 0)}')
        elif t == 'throwable':
            lines.append(f'Метательное · урон {info.get("dmg", 0)}')
        elif t == 'ammo':
            lines.append('Боеприпасы для лука')
        elif t and t.startswith('armor_'):
            kind = ARMOR_KIND_RU.get(t[6:], 'броня')
            lines.append(f'Броня ({kind}) · защита {info.get("def", 0)}')
            st = SET_BONUSES.get(info.get('set'))
            if st: lines.append(f'Сет «{st["name"]}» — при полном комплекте')
            col = (185, 210, 255)
        elif t == 'acc':
            eff = ACC_EFFECTS_RU.get(info.get('effect'), '')
            lines.append(f'Аксессуар · {eff}' if eff else 'Аксессуар')
            col = (205, 165, 255)
        elif t == 'consumable':
            if info.get('heal'): lines.append(f'Лечит {info["heal"]} HP')
            if info.get('mana'): lines.append(f'Восстанавливает {info["mana"]} маны')
            if not (info.get('heal') or info.get('mana')): lines.append('Расходник')
            col = (160, 255, 160)
        elif t == 'summon':
            nm = SUMMON_BOSS_RU.get(iid, 'босса')
            extra = ' (только в аду!)' if iid == FLESH_DOLL else ''
            lines.append(f'Призывает: {nm}{extra}')
            col = (255, 145, 120)
        elif t == 'coin':
            lines.append(f'Монета · ценность {info.get("value", 1)}')
            col = (255, 215, 80)
        elif t == 'pet':
            lines.append('Питомец — следует за вами')
            col = (150, 220, 255)
        elif t == 'bucket':
            fill = info.get('fill')
            lines.append('Ведро воды' if fill == 'water' else ('Ведро лавы' if fill == 'lava' else 'Пустое ведро'))
        elif t == 'mat':
            lines.append('Материал для крафта')
        else:
            lines.append('Предмет')
        return info.get('name', '?'), lines, col
    if iid in BLOCKS:
        b = BLOCKS[iid]
        hard = b.get('hard', 1)
        tip = f'Блок · крепость {hard}' + (' (нужна кирка)' if hard >= 3 else '')
        return b.get('name', 'Блок'), [tip], (205, 205, 215)
    return '?', [], (200, 200, 200)

# ==================== ДОСТИЖЕНИЯ ====================
ACHIEVEMENTS = [
    {'key':'first_blood','name':'Первая кровь','desc':'Убить первого врага'},
    {'key':'slayer_50','name':'Гроза монстров','desc':'Убить 50 врагов'},
    {'key':'boss_eye','name':'Охотник на глаз','desc':'Победить Глаз Ктулху'},
    {'key':'boss_skeletron','name':'Костолом','desc':'Победить Скелетрона'},
    {'key':'boss_slime','name':'Королевская охота','desc':'Победить Короля слизней'},
    {'key':'boss_wall','name':'Стену на дыбы','desc':'Победить Стену Плоти'},
    {'key':'boss_worm','name':'Змеелов','desc':'Победить Пожирателя миров'},
    {'key':'star','name':'Звездочёт','desc':'Собрать падающую звезду'},
    {'key':'explorer','name':'Кладоискатель','desc':'Открыть сундук пирамиды, храма, руин или ледяной пещеры'},
    {'key':'diamond','name':'Алмазный шанс','desc':'Добыть алмазную руду'},
    {'key':'hell','name':'Дорога в ад','desc':'Спуститься в ад'},
    {'key':'rich','name':'Богач','desc':'Накопить 1 золотую монету'},
    {'key':'crafter','name':'Мастеровой','desc':'Скрафтить 20 предметов'},
    {'key':'deep_mine','name':'Шахтёр','desc':'Добыть 500 блоков'},
    {'key':'builder','name':'Архитектор','desc':'Поставить 200 блоков'},
    {'key':'level_10','name':'Опытный','desc':'Достичь 10 уровня'},
    {'key':'dungeon','name':'Тайны подземелья','desc':'Открыть сундук в подземелье'},
    {'key':'bucket','name':'Жидкость за пазухой','desc':'Наполнить ведро'},
    {'key':'death','name':'Первая смерть','desc':'Погибнуть (неизбежно)'},
    {'key':'hardmode','name':'Хардкор','desc':'Активировать хардмод'},
    {'key':'multiplayer','name':'Вместе веселее','desc':'Играть по сети'},
    {'key':'pvp_win','name':'Дуэлянт','desc':'Победить игрока в PvP'},
]
ACH_BY_KEY = {a['key']: a for a in ACHIEVEMENTS}

def item_name(iid):
    if iid in BLOCKS: return BLOCKS[iid]['name']
    if iid in ITEMS: return ITEMS[iid]['name']
    return "?"

def item_color(iid):
    if iid in BLOCKS:
        c = BLOCKS[iid]['color']
        return c if c else GRAY
    if iid in ITEMS: return ITEMS[iid]['color']
    return GRAY

def is_block(iid): return iid in BLOCKS and iid != AIR and not BLOCKS[iid].get('liquid')
def lighten(c, amt=40): return tuple(min(255, ch + amt) for ch in c)
def darken(c, amt=40): return tuple(max(0, ch - amt) for ch in c)

# ==================== ЭКОНОМИКА (монеты) ====================
# 1 золотая = 10 серебряных = 100 медных (медь-эквивалент)
COIN_VALUE = {COPPER_COIN: 1, SILVER_COIN: 10, GOLD_COIN: 100}
SELL_ORE_VALUES = {COAL: 4, COPPER_ORE: 6, IRON_ORE: 10, GOLD_ORE: 18, RUBY_ORE: 35,
                   DIAMOND_ORE: 40, OBSIDIAN: 12, CRYSTAL_ORE: 30, HELL_STONE: 22,
                   COBALT_ORE: 50, MYTHRIL_ORE: 70, ADAMANTITE_ORE: 90,
                   DUNGEON_BRICK: 8, BRICK: 3, GLASS: 2, SAND: 1, SNOW: 1}

def coin_count():
    """Всего денег в инвентаре, в меди-эквивалентах."""
    try:
        return sum(COIN_VALUE.get(s[0], 0) * s[1] for s in inv.slots if s)
    except Exception:
        return 0

def add_coins(amount):
    """Выдать деньги монетами максимального номинала."""
    g, rem = divmod(int(max(0, amount)), 100)
    s, m = divmod(rem, 10)
    if g: inv.add(GOLD_COIN, g)
    if s: inv.add(SILVER_COIN, s)
    if m: inv.add(COPPER_COIN, m)

def spend_coins(amount):
    """Списать amount меди-эквивалентов любыми монетами. True — хватило."""
    amount = int(amount)
    if coin_count() < amount:
        return False
    rest = coin_count() - amount
    for iid in (GOLD_COIN, SILVER_COIN, COPPER_COIN):
        c = inv.count(iid)
        if c: inv.remove(iid, c)
    add_coins(rest)
    return True

def money_str():
    c = coin_count()
    g, rem = divmod(c, 100); s, m = divmod(rem, 10)
    parts = []
    if g: parts.append(f"{g}з")
    if s: parts.append(f"{s}с")
    if m or not parts: parts.append(f"{m}м")
    return " ".join(parts)

def value_of(iid):
    """Цена продажи предмета (в меди-эквивалентах)."""
    if iid in COIN_VALUE: return 0  # монеты не продаются
    info = ITEMS.get(iid, {})
    if 'value' in info: return info['value']
    if iid in SELL_ORE_VALUES: return SELL_ORE_VALUES[iid]
    t = info.get('type', '')
    if t == 'sword': return max(5, info.get('dmg', 10) * 2)
    if t == 'pick': return max(8, info.get('power', 2) * 7)
    if t == 'acc': return 60
    if t == 'consumable': return 12
    if t == 'ammo': return 1
    if t == 'mat': return 10
    if t == 'summon': return 50
    if t == 'throwable': return 30
    if t in ('staff', 'book'): return 45
    if t == 'bow': return 25
    return 1

def has_acc_effect(effect):
    """Надет ли аксессуар с данным эффектом."""
    try:
        return any(iid is not None and ITEMS.get(iid, {}).get('effect') == effect
                   for iid in inv.accessories)
    except Exception:
        return False

def _read_save_file(fpath):
    """Читает сейв: новый (zlib-сжатый) или старый (чистый json). None — нельзя."""
    try:
        with open(fpath, 'rb') as f:
            raw = f.read()
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass  # старый несжатый формат
        return json.loads(raw.decode('utf-8'))
    except Exception:
        return None

# ==================== ЛИДЕРБОРД (локальные рекорды) ====================
def leaderboard_load():
    """Список рекордов из leaderboard.json ([] — файла нет)."""
    try:
        with open(LEADERBOARD_FILE) as f:
            data = json.load(f)
        recs = data.get('records', [])
        return recs if isinstance(recs, list) else []
    except Exception:
        return []

def leaderboard_save(recs):
    try:
        with open(LEADERBOARD_FILE, 'w') as f:
            json.dump({'records': recs[:10]}, f)
    except Exception:
        pass

def leaderboard_score(stats, coins):
    """Итоговый счёт мира: монеты + боссы + убийства + добыча."""
    return (int(coins) + stats.get('bosses', 0) * 1000
            + stats.get('killed', 0) * 10 + stats.get('mined', 0) * 2)

def leaderboard_update(game):
    """Обновить запись текущего мира в рекордах (при сохранении)."""
    try:
        if getattr(game, 'is_client', False):
            return  # чужой мир — не пишем
        coins = coin_count()
        stats = getattr(game, 'stats', {})
        entry = {
            'name': getattr(game.net, 'nickname', 'Игрок'),
            'score': leaderboard_score(stats, coins),
            'coins': coins,
            'mined': stats.get('mined', 0), 'placed': stats.get('placed', 0),
            'killed': stats.get('killed', 0), 'crafted': stats.get('crafted', 0),
            'bosses': stats.get('bosses', 0), 'deaths': stats.get('deaths', 0),
            'days': getattr(game, 'days_played', 1),
            'size': getattr(game, 'world_size', 'medium'),
            'hardmode': bool(getattr(game, 'hardmode', False)),
            'slot': game.current_slot,
            'date': time.strftime('%Y-%m-%d %H:%M'),
        }
        recs = [r for r in leaderboard_load() if r.get('slot') != game.current_slot]
        recs.append(entry)
        recs.sort(key=lambda r: r.get('score', 0), reverse=True)
        leaderboard_save(recs)
    except Exception:
        pass

# ==================== БЭКАПЫ МИРОВ («облако») ====================
def backup_world(fpath):
    """Копия сейва в cloud_backup/ с временем в имени; хранятся последние BACKUP_KEEP."""
    try:
        if not os.path.exists(fpath):
            return
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = time.strftime('%Y%m%d_%H%M%S')
        bname = os.path.splitext(os.path.basename(fpath))[0]
        with open(fpath, 'rb') as src:
            raw = src.read()
        with open(os.path.join(BACKUP_DIR, f'{bname}_{stamp}.json'), 'wb') as dst:
            dst.write(raw)
        # почистить старые, кроме последних BACKUP_KEEP на каждый слот
        for prefix in ('savegame', 'savegame_1', 'savegame_2', 'savegame_3'):
            files = sorted(fn for fn in os.listdir(BACKUP_DIR)
                           if fn.startswith(prefix + '_') and fn.endswith('.json'))
            for old in files[:-BACKUP_KEEP]:
                try: os.remove(os.path.join(BACKUP_DIR, old))
                except Exception: pass
    except Exception:
        pass

def newest_backup(fpath):
    """Свежий бэкап данного слота (для восстановления), None — нет."""
    try:
        if not os.path.isdir(BACKUP_DIR):
            return None
        bname = os.path.splitext(os.path.basename(fpath))[0]
        files = sorted(fn for fn in os.listdir(BACKUP_DIR)
                       if fn.startswith(bname + '_') and fn.endswith('.json'))
        return os.path.join(BACKUP_DIR, files[-1]) if files else None
    except Exception:
        return None

# ==================== ТЕКСТУРЫ БЛОКОВ ====================
_block_cache = {}

# LUT прозрачности блоков (для цикла стен) — дешевле, чем BLOCKS[b]['opaque']
_OPAQUE_LUT = [False] * (max(BLOCKS) + 1)
for _bid, _bd in BLOCKS.items():
    _OPAQUE_LUT[_bid] = bool(_bd['opaque'])
_OPQ_N = len(_OPAQUE_LUT)

# ==================== КАРТА МИРА (канвас 1px/тайл) ====================
_MAP_BG = (16, 18, 30)

def _map_lut_py():
    """Палитра большой карты: список цветов по id блока."""
    lut = [(80, 80, 80)] * 64  # всё прочее — серый
    def put(i, c):
        if 0 <= i < 64: lut[i] = c
    put(AIR, _MAP_BG)  # воздух — тёмный фон: небо и пещеры читаются на карте
    put(GRASS, (60, 180, 60)); put(JUNGLE_GRASS, (60, 180, 60))
    put(DIRT, (120, 80, 50)); put(SAND, (220, 200, 140))
    put(SNOW, (240, 240, 250)); put(STONE, (120, 120, 130))
    put(WATER, (40, 90, 200)); put(LAVA, (255, 100, 0))
    put(HELL_STONE, (80, 20, 20)); put(OBSIDIAN, (60, 45, 90))
    for oid in (COPPER_ORE, IRON_ORE, GOLD_ORE, COAL, DIAMOND_ORE, RUBY_ORE,
                CRYSTAL_ORE, COBALT_ORE, MYTHRIL_ORE, ADAMANTITE_ORE):
        put(oid, (200, 200, 100))
    put(DUNGEON_BRICK, (60, 70, 140)); put(CRIMSON_STONE, (120, 40, 60))
    put(WOOD, (60, 150, 60)); put(LEAVES, (60, 150, 60))
    put(TORCH, (255, 200, 90)); put(CHEST, (240, 200, 60))
    put(METEOR, (96, 84, 78))
    put(SPIKE, (150, 160, 175)); put(JUNGLE_BRICK, (70, 140, 80)); put(SANDSTONE, (200, 175, 125))
    put(PLANKS, (150, 110, 60)); put(GLASS, (170, 200, 230)); put(BRICK, (150, 70, 60))
    put(WORKBENCH, (140, 100, 55)); put(FURNACE, (110, 110, 120)); put(ANVIL, (90, 95, 110))
    return lut

_MAP_LUT_PY = None

def build_map_canvas(world):
    """Канвас карты 1 пиксель на тайл. numpy — мгновенно; без numpy — фолбэк."""
    global _MAP_LUT_PY
    if _MAP_LUT_PY is None:
        _MAP_LUT_PY = _map_lut_py()
    surf = pygame.Surface((WORLD_W, WORLD_H))
    surf.fill(_MAP_BG)
    if _np is not None:
        lut = _np.array(_MAP_LUT_PY, dtype=_np.uint8)
        flat = _np.array(world, dtype=_np.int32)
        flat[flat < 0] = 0
        flat[flat >= 64] = 63
        rgb = lut[flat]  # (W, H, 3)
        pygame.surfarray.blit_array(surf, rgb)
    else:
        # Быстрый фолбэк без numpy: горизонтальные «прогоны» одного цвета
        # рисуем одним rect'ом (земля/камень лежат длинными слоями),
        # вместо set_at на каждый тайл — на 1-2 порядка меньше вызовов.
        lut = _MAP_LUT_PY
        for y in range(WORLD_H):
            x = 0
            while x < WORLD_W:
                b = world[x][y]
                if not b:
                    x += 1; continue
                c = lut[b] if 0 <= b < 64 else (80, 80, 80)
                x2 = x + 1
                while x2 < WORLD_W:
                    b2 = world[x2][y]
                    if not b2: break
                    c2 = lut[b2] if 0 <= b2 < 64 else (80, 80, 80)
                    if c2 != c: break
                    x2 += 1
                pygame.draw.rect(surf, c, (x, y, x2 - x, 1))
                x = x2
    return surf

def get_block_surface(bid, color, neighbors=None, variant=0):
    # neighbors: dict {'l','r','t','b'} или кортеж (l, r, t, b) — кортеж быстрее
    if neighbors is None:
        nbt = (False, False, False, False)
    elif isinstance(neighbors, dict):
        nbt = (neighbors['l'], neighbors['r'], neighbors['t'], neighbors['b'])
    else:
        nbt = tuple(neighbors)
    key = (bid, color, nbt, variant)
    if key in _block_cache: return _block_cache[key]
    surf = pygame.Surface((TILE, TILE), pygame.SRCALPHA)
    surf.fill(color)
    rng = random.Random((hash((bid, color)) & 0xFFFFFFFF) + variant * 7919)
    def px(x, y, col, s=1):
        if 0 <= x < TILE and 0 <= y < TILE:
            pygame.draw.rect(surf, col, (x, y, s, s))
    def pebble(x, y, r, col):
        if -r < x < TILE and -r < y < TILE:
            pygame.draw.circle(surf, col, (int(x), int(y)), r)
    lc = lighten(color, 50); dc = darken(color, 55)
    # объёмная фаска: свет сверху-слева, тень снизу-справа
    if not nbt[2]:
        pygame.draw.line(surf, lc, (0, 0), (TILE-1, 0), 1)
        pygame.draw.line(surf, darken(lc, 20), (0, 1), (TILE-1, 1), 1)
    if not nbt[0]:
        pygame.draw.line(surf, lc, (0, 0), (0, TILE-1), 1)
        pygame.draw.line(surf, darken(lc, 20), (1, 0), (1, TILE-1), 1)
    if not nbt[3]:
        pygame.draw.line(surf, dc, (0, TILE-1), (TILE-1, TILE-1), 1)
        pygame.draw.line(surf, darken(dc, 20), (0, TILE-2), (TILE-1, TILE-2), 1)
    if not nbt[1]:
        pygame.draw.line(surf, dc, (TILE-1, 0), (TILE-1, TILE-1), 1)
        pygame.draw.line(surf, darken(dc, 20), (TILE-2, 0), (TILE-2, TILE-1), 1)

    def crack(start_x, start_y, steps, col, s=1):
        """Хаотичная трещина-полилиния."""
        cxp, cyp = start_x, start_y
        dxs, dys = rng.choice([(-1, 0), (1, 0), (0, 1), (1, 1), (-1, 1)])
        for _ in range(steps):
            px(cxp, cyp, col, s)
            if rng.random() < 0.3: px(cxp+1, cyp, darken(col, 20), 1)
            cxp += dxs + rng.randint(-1, 1); cyp += dys + rng.randint(-1, 1)
            if not (1 <= cxp < TILE-1 and 1 <= cyp < TILE-1): break

    if bid == DIRT:
        # комья и камешки
        for _ in range(14):
            x, y = rng.randint(2, TILE-3), rng.randint(2, TILE-3)
            r = rng.randint(1, 3)
            c = darken(color, rng.randint(12, 30)) if rng.random() < 0.55 else lighten(color, rng.randint(10, 25))
            pebble(x, y, r, c)
            if r >= 2: pebble(x-r//2, y-r//2, 1, lighten(c, 25))
        for _ in range(10):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), darken(color, 45), 1)
        for _ in range(4):  # мелкие камешки-вкрапления
            x, y = rng.randint(3, TILE-4), rng.randint(3, TILE-4)
            px(x, y, (128, 124, 118), 2); px(x, y, (165, 160, 152), 1)
        for _ in range(2):  # корни/прожилки
            crack(rng.randint(2, TILE-5), rng.randint(2, TILE-9), rng.randint(3, 5), darken(color, 50))
    elif bid == GRASS:
        # земляная основа с комьями
        for _ in range(8):
            x, y = rng.randint(2, TILE-3), rng.randint(6, TILE-3)
            pebble(x, y, rng.randint(1, 2), darken(color, rng.randint(15, 30)))
        if not nbt[2]:
            # тёмная полоса перехода + травинки двух оттенков
            for x in range(TILE):
                pygame.draw.line(surf, (48, 128, 48), (x, 4), (x, 6), 1)
                h = rng.randint(5, 11)
                base_g = rng.randint(0, 30)
                for dy in range(h):
                    shade = 1.0 - dy / max(1, h)
                    c = (int(45+base_g*shade+rng.randint(0,12)), int(150+base_g+dy*4), int(40+base_g*shade))
                    px(x, dy, c, 1)
                if rng.random() < 0.18:  # травинка наклонная
                    bx2 = x + rng.choice([-1, 1])
                    if 0 <= bx2 < TILE: px(bx2, 0, (110, 200, 90), 1)
            # цветочки
            for _ in range(rng.randint(1, 2)):
                fx, fy = rng.randint(3, TILE-5), rng.randint(1, 4)
                fcol = rng.choice([(255, 220, 80), (235, 90, 90), (240, 240, 240)])
                px(fx, fy, fcol, 2); px(fx+1, fy+1, fcol, 1)
                px(fx, fy+1, (255, 150, 40), 1); px(fx+1, fy, lighten(fcol, 40), 1)
    elif bid in (STONE, CRIMSON_STONE, HELL_STONE, METEOR):
        # диагональная светотень крупными пятнами
        for _ in range(6):
            x, y = rng.randint(0, TILE-8), rng.randint(0, TILE-8)
            c = lighten(color, rng.randint(8, 18)) if (x + y) < TILE - 6 else darken(color, rng.randint(8, 18))
            pebble(x+3, y+3, rng.randint(3, 5), c)
        for _ in range(18):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2),
               darken(color, rng.randint(10, 25)) if rng.random() < 0.5 else lighten(color, rng.randint(8, 20)), 1)
        # 1-2 трещины
        for _ in range(rng.randint(1, 2)):
            crack(rng.randint(3, TILE-8), rng.randint(3, TILE-8), rng.randint(4, 8), darken(color, 40))
        # минеральные вкрапления (кварц)
        for _ in range(rng.randint(2, 3)):
            qx, qy = rng.randint(2, TILE-4), rng.randint(2, TILE-4)
            px(qx, qy, (170, 178, 188), 2); px(qx + 1, qy + 1, (212, 218, 226), 1)
        if bid == CRIMSON_STONE:
            for _ in range(2):
                crack(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(4, 7), (150, 45, 65))
                crack(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(3, 5), (200, 80, 100))
        if bid == HELL_STONE:
            # светящиеся лавовые жилы
            for _ in range(rng.randint(2, 3)):
                crack(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(5, 8), (200, 60, 10), 2)
            for _ in range(6):
                px(rng.randint(2, TILE-3), rng.randint(2, TILE-3), (255, 150, 40), 1)
            for _ in range(3):
                px(rng.randint(2, TILE-3), rng.randint(2, TILE-3), (255, 220, 90), 1)
        if bid == METEOR:
            # метеоритовая руда: тёмный сплав с горящими оранжевыми и зелёными вкраплениями
            for _ in range(3):
                px(rng.randint(2, TILE-4), rng.randint(2, TILE-4), (255, 140, 50), 2)
            for _ in range(2):
                px(rng.randint(2, TILE-4), rng.randint(2, TILE-4), (150, 255, 160), 1)
    elif bid == ICE:
        # голубой лёд: диагональная светотень, блики-гранулы и трещины
        for _ in range(5):
            x, y = rng.randint(0, TILE-8), rng.randint(0, TILE-8)
            c2 = lighten(color, rng.randint(6, 16)) if (x + y) < TILE - 6 else darken(color, rng.randint(6, 16))
            pebble(x+3, y+3, rng.randint(3, 5), c2)
        for _ in range(2):
            crack(rng.randint(2, TILE-9), rng.randint(2, TILE-9), rng.randint(3, 6), lighten(color, 45))
        for _ in range(rng.randint(1, 2)):
            crack(rng.randint(3, TILE-8), rng.randint(3, TILE-8), rng.randint(4, 7), darken(color, 35))
        for _ in range(6):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), (235, 248, 255), 1)
    elif bid == CACTUS:
        # ребристый кактус с колючками
        for x in range(0, TILE, 6):
            pygame.draw.line(surf, darken(color, 35), (x+2, 1), (x+2, TILE-2), 1)
            pygame.draw.line(surf, lighten(color, 25), (x+4, 1), (x+4, TILE-2), 1)
        for _ in range(8):
            sx2, sy2 = rng.randint(1, TILE-2), rng.randint(1, TILE-2)
            px(sx2, sy2, (240, 240, 220), 1)
            if rng.random() < 0.5: px(min(TILE-2, sx2+1), max(0, sy2-1), (210, 210, 190), 1)
    elif bid == VINE:
        # висячие лианы на прозрачном фоне
        for _ in range(3):
            vx3 = rng.randint(3, TILE-4)
            vy3 = rng.randint(4, TILE-3)
            sways = rng.choice((-1, 1))
            for k in range(vy3):
                xx = vx3 + (sways if (k // 3) % 2 else 0)
                if 0 <= xx < TILE: px(xx, k, darken(color, rng.randint(10, 35)), 1)
            px(vx3, min(TILE-2, vy3), lighten(color, 30), 2)
        for _ in range(3):
            px(rng.randint(2, TILE-3), rng.randint(1, TILE-2), (90, 190, 90), 1)
    elif bid == CRIMSON_HEART:
        # багряное сердце: пульсирующий алый орб
        cxh, cyh = TILE//2, TILE//2
        pygame.draw.circle(surf, (90, 20, 25), (cxh, cyh), 10)
        pygame.draw.circle(surf, (200, 40, 60), (cxh, cyh), 8)
        pygame.draw.circle(surf, (255, 90, 110), (cxh - 2, cyh - 3), 3)
        pygame.draw.circle(surf, (255, 150, 160), (cxh - 3, cyh - 4), 1)
        pygame.draw.line(surf, (120, 25, 35), (cxh - 3, cyh + 2), (cxh, cyh + 6), 1)
        pygame.draw.line(surf, (120, 25, 35), (cxh + 3, cyh + 2), (cxh, cyh + 6), 1)
        for _ in range(5):
            px(rng.randint(2, TILE-3), rng.randint(2, TILE-3), (150, 45, 65), 1)
    elif bid == WOOD:
        # вертикальные волокна разной ширины
        x = 0
        while x < TILE:
            w = rng.randint(2, 4)
            shade = rng.randint(-25, 18)
            for xx in range(x, min(x + w, TILE)):
                for yy in range(TILE):
                    v = shade + rng.randint(-6, 6)
                    px(xx, yy, lighten(color, v) if v > 0 else darken(color, -v), 1)
            x += w
        # горизонтальные сучки-чёрточки
        for _ in range(7):
            y = rng.randint(1, TILE-2); xg = rng.randint(1, TILE-5)
            w = rng.randint(2, 4)
            for i in range(w):
                px(xg + i, y, darken(color, 35 + rng.randint(0, 15)), 1)
        if variant % 3 == 1:
            # сучок с кольцами
            kx, ky = rng.randint(8, TILE-9), rng.randint(6, TILE-8)
            for rr, cc in [(4, darken(color, 45)), (3, darken(color, 25)), (2, lighten(color, 10)), (1, darken(color, 40))]:
                pygame.draw.circle(surf, cc, (kx, ky), rr, 1)
        # тёмная кора по краям (если рядом нет дерева — фаска уже есть)
        if nbt[0]: pygame.draw.line(surf, darken(color, 20), (2, 0), (2, TILE), 1)
        if nbt[1]: pygame.draw.line(surf, darken(color, 20), (TILE-3, 0), (TILE-3, TILE), 1)
    elif bid == LEAVES:
        palette = [(50,150,50),(70,175,60),(95,205,75),(60,165,55),(115,225,95),(45,135,45)]
        for y in range(TILE):
            for x in range(TILE):
                if rng.random() < 0.5:
                    px(x, y, rng.choice(palette), 1)
        # нижние ряды темнее (глубина кроны)
        for x in range(TILE):
            if rng.random() < 0.7: px(x, TILE-2, (35, 110, 40), 1)
            if rng.random() < 0.5: px(x, TILE-1, (30, 95, 35), 1)
        for _ in range(9):  # светлые пучки
            lx, ly = rng.randint(2, TILE-6), rng.randint(1, TILE-7)
            pygame.draw.polygon(surf, (150, 235, 110),
                                [(lx, ly), (lx+4, ly+1), (lx+3, ly+4), (lx-1, ly+2)])
        for _ in range(4):  # тёмные «дыры» в кроне
            lx, ly = rng.randint(2, TILE-6), rng.randint(2, TILE-6)
            pygame.draw.ellipse(surf, (40, 115, 45), (lx, ly, 3, 4))
    elif bid == PLANKS:
        for row, y in enumerate(range(0, TILE, 8)):
            pygame.draw.line(surf, darken(color, 55), (0, y), (TILE, y), 1)
            pygame.draw.line(surf, lighten(color, 25), (0, y+1), (TILE, y+1), 1)
            # вертикальный стык досок со сдвигом по рядам
            joint = 6 + (variant * 5 + row * 11) % (TILE - 12)
            pygame.draw.line(surf, darken(color, 45), (joint, y), (joint, y+8), 1)
            px((joint + 3) % TILE, y+3, (70, 70, 70), 1)   # гвоздь
            px((joint + TILE//2) % TILE, y+5, (70, 70, 70), 1)
            # волокна дуги
            for _ in range(2):
                gy = y + rng.randint(3, 6); gx = rng.randint(2, TILE-8)
                pygame.draw.arc(surf, darken(color, 22), (gx, gy-2, 7, 5), 3.4, 6.0, 1)
    elif bid == SAND:
        for y in range(TILE):
            for x in range(TILE):
                r = rng.random()
                if r < 0.30: px(x, y, darken(color, rng.randint(8, 22)))
                elif r > 0.72: px(x, y, lighten(color, rng.randint(8, 20)))
        # волны-ряби по диагонали
        for band in range(2):
            x0 = (variant * 6 + band * 11) % TILE
            for i in range(TILE + 10):
                xx = x0 + i - 5
                yy = (i + band * 7) % TILE
                if 0 <= xx < TILE: px(xx, yy, lighten(color, 26), 1)
        for _ in range(6):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), (170, 150, 95), 1)
    elif bid == SNOW:
        for _ in range(14):
            pebble(rng.randint(2, TILE-3), rng.randint(2, TILE-3), rng.randint(1, 2), (250, 252, 255))
        for _ in range(10):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), (205, 222, 248), 1)
        for _ in range(5):  # искры
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), WHITE, 1)
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), (180, 205, 240), 1)
        if not nbt[3]:
            for x in range(0, TILE, 5):  # наплывы снега снизу
                pygame.draw.arc(surf, (215, 230, 250), (x, TILE-5, 7, 6), 3.6, 5.9, 2)
    elif bid == JUNGLE_GRASS:
        for _ in range(10):
            pebble(rng.randint(2, TILE-3), rng.randint(5, TILE-3), rng.randint(1, 2), darken(color, rng.randint(15, 30)))
        if not nbt[2]:
            for x in range(TILE):
                h = rng.randint(7, 13)
                for dy in range(h):
                    c = (int(20+rng.randint(0, 25)), int(170+dy*3+rng.randint(0, 20)), int(20+rng.randint(0, 20)))
                    px(x, dy, c, 1)
                if rng.random() < 0.3:  # лианы свисают
                    vx = x; vy = 2
                    for _ in range(rng.randint(2, 5)):
                        px(vx, vy, (35, 130, 30), 1)
                        vy += 1
                        if rng.random() < 0.4: vx += rng.choice([-1, 1])
                        if vy >= TILE: break
            for _ in range(2):
                fx, fy = rng.randint(2, TILE-4), rng.randint(1, 5)
                px(fx, fy, (255, 120, 180), 2); px(fx+1, fy+1, (255, 200, 230), 1)
    elif bid in (COPPER_ORE, IRON_ORE, GOLD_ORE, COAL, DIAMOND_ORE, RUBY_ORE, CRYSTAL_ORE, COBALT_ORE, MYTHRIL_ORE, ADAMANTITE_ORE):
        st = (120,120,130)
        for _ in range(5):
            pebble(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(2, 4),
                   darken(st, rng.randint(10, 25)) if rng.random() < 0.5 else lighten(st, rng.randint(8, 18)))
        for _ in range(10):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), darken(st, 22), 1)
        ore_col = BLOCKS[bid]['color']
        ore_hi = lighten(ore_col, 95); ore_lo = darken(ore_col, 55)
        if bid == COAL:
            # тёмные угловатые глыбы
            for _ in range(rng.randint(3, 5)):
                cx2, cy2 = rng.randint(5, TILE-7), rng.randint(5, TILE-7)
                pygame.draw.polygon(surf, (38, 38, 42),
                                    [(cx2-2, cy2), (cx2, cy2-3), (cx2+3, cy2-1), (cx2+2, cy2+3), (cx2-1, cy2+2)])
                px(cx2-1, cy2-1, (85, 85, 92), 1)
        elif bid == CRYSTAL_ORE:
            # вертикальные кристаллы с белым ядром
            for _ in range(rng.randint(2, 3)):
                cx2 = rng.randint(6, TILE-7); cy2 = rng.randint(7, TILE-8); hgt = rng.randint(6, 9)
                pygame.draw.polygon(surf, ore_col,
                                    [(cx2, cy2-hgt), (cx2+3, cy2+2), (cx2, cy2+3), (cx2-3, cy2+2)])
                pygame.draw.line(surf, (235, 215, 255), (cx2, cy2-hgt+2), (cx2, cy2+1), 1)
                px(cx2-1, cy2-hgt+2, ore_hi, 1)
        else:
            # гранёные самородки: ромб с бликом и тенью + мелкие осколки
            for _ in range(rng.randint(2, 4)):
                cx2, cy2 = rng.randint(5, TILE-7), rng.randint(5, TILE-7)
                pygame.draw.polygon(surf, ore_col,
                                    [(cx2, cy2-3), (cx2+3, cy2), (cx2, cy2+3), (cx2-3, cy2)])
                pygame.draw.line(surf, ore_hi, (cx2-1, cy2-2), (cx2+1, cy2-2), 1)
                px(cx2, cy2-1, lighten(ore_col, 140), 1)
                pygame.draw.line(surf, ore_lo, (cx2-2, cy2+2), (cx2+2, cy2+2), 1)
            for _ in range(3):
                gx, gy = rng.randint(2, TILE-3), rng.randint(2, TILE-3)
                px(gx, gy, ore_col, 2); px(gx, gy-1, ore_hi, 1)
            if bid == GOLD_ORE:
                for _ in range(2):
                    px(rng.randint(2, TILE-3), rng.randint(2, TILE-3), (255, 245, 160), 1)
    elif bid == OBSIDIAN:
        for _ in range(5):
            pebble(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(2, 4),
                   (30, 12, 48) if rng.random() < 0.5 else (12, 4, 22))
        # диагональные фиолетовые блики-стеклянность
        for band in range(2):
            x0 = (variant * 5 + band * 12) % TILE
            for i in range(TILE):
                xx = x0 + i
                if xx < TILE: px(xx, i, (52, 22, 76), 1)
                if xx+1 < TILE: px(xx+1, i, (70, 30, 100), 1)
        for _ in range(3):
            crack(rng.randint(2, TILE-6), rng.randint(2, TILE-6), rng.randint(3, 6), (95, 40, 130))
        if not nbt[2]:
            pygame.draw.line(surf, (110, 60, 140), (2, 2), (TILE//2, 2), 1)
    elif bid == DUNGEON_BRICK:
        mortar = (26, 32, 66)
        for row, y in enumerate(range(0, TILE, 8)):
            offset = 8 if row % 2 else 0
            pygame.draw.line(surf, mortar, (0, y), (TILE, y), 1)
            for x in range(offset % 16, TILE + 16, 16):
                pygame.draw.line(surf, mortar, (x % TILE, y), (x % TILE, y+8), 1)
            # кирпичи с разбросом оттенка
            for x in range(offset % 16, TILE, 16):
                shade = rng.randint(-14, 14)
                face = lighten(color, shade) if shade > 0 else darken(color, -shade)
                bx2 = (x + 1) % TILE
                pygame.draw.rect(surf, face, (bx2, y+1, 14, 7))
                pygame.draw.line(surf, lighten(face, 18), (bx2, y+1), (bx2+13, y+1), 1)
                pygame.draw.line(surf, darken(face, 25), (bx2, y+7), (bx2+13, y+7), 1)
            if rng.random() < 0.35:
                crack(rng.randint(3, TILE-6), y + rng.randint(2, 6), rng.randint(3, 5), mortar)
    elif bid == WORKBENCH:
        # столешница с досками + ножки + инструменты
        pygame.draw.rect(surf, lighten(color, 30), (1, 6, TILE-2, 9))
        for y2 in (9, 12):
            pygame.draw.line(surf, darken(color, 35), (1, y2), (TILE-2, y2), 1)
        pygame.draw.line(surf, lighten(color, 60), (1, 6), (TILE-2, 6), 1)
        for x2 in (4, TILE-9):
            pygame.draw.rect(surf, darken(color, 45), (x2, 15, 4, TILE-16))
            pygame.draw.line(surf, darken(color, 60), (x2, 15), (x2, TILE-2), 1)
        # молоток слева, пила справа
        pygame.draw.rect(surf, (110, 70, 40), (6, 3, 2, 5))
        pygame.draw.rect(surf, (150, 150, 158), (4, 1, 6, 3))
        pygame.draw.rect(surf, (170, 170, 178), (TILE-12, 4, 8, 2))
        for i in range(3): px(TILE-12 + i*3, 6, (140, 140, 148), 1)
    elif bid == FURNACE:
        # каменный корпус с кладкой + арка топки с огнём
        for row, y in enumerate(range(2, TILE-2, 7)):
            for x in range(2 + (4 if row % 2 else 0), TILE-2, 8):
                pygame.draw.rect(surf, lighten(color, rng.randint(-16, 14)), (x, y, 7, 6))
                pygame.draw.rect(surf, darken(color, 45), (x, y, 7, 6), 1)
        pygame.draw.rect(surf, darken(color, 50), (2, 2, TILE-4, TILE-4), 1)
        # арка топки
        pygame.draw.rect(surf, (25, 18, 14), (8, 15, TILE-16, TILE-18))
        pygame.draw.circle(surf, (25, 18, 14), (TILE//2, 15), (TILE-16)//2)
        pygame.draw.circle(surf, (255, 120, 30), (TILE//2, TILE-9), 5)
        pygame.draw.circle(surf, (255, 190, 70), (TILE//2, TILE-9), 3)
        pygame.draw.circle(surf, (255, 255, 200), (TILE//2, TILE-10), 1)
        for _ in range(3):  # искры
            px(rng.randint(TILE//2-3, TILE//2+3), rng.randint(12, 16), (255, 220, 120), 1)
    elif bid == ANVIL:
        # рог + тело + основание с бликами металла
        pygame.draw.rect(surf, darken(color, 30), (5, TILE//2+6, TILE-10, TILE//2-8))
        pygame.draw.rect(surf, color, (3, TILE//2, TILE-6, 6))
        pygame.draw.rect(surf, darken(color, 45), (10, TILE//2+12, TILE-20, 4))
        pygame.draw.polygon(surf, lighten(color, 25),
                            [(3, TILE//2), (TILE//2-2, TILE//2-7), (TILE-6, TILE//2-3), (TILE-6, TILE//2+2), (TILE-3, TILE//2)])
        pygame.draw.line(surf, lighten(color, 70), (4, TILE//2-1), (TILE-4, TILE//2-1), 1)
        pygame.draw.line(surf, darken(color, 60), (6, TILE//2+5), (TILE-6, TILE//2+5), 1)
    elif bid == CHEST:
        # деревянный сундук с металлическими полосами и замком
        body = (150, 105, 55)
        pygame.draw.rect(surf, body, (2, 7, TILE-4, TILE-9))
        for y2 in (12, 17, 22):
            pygame.draw.line(surf, darken(body, 35), (3, y2), (TILE-3, y2), 1)
        pygame.draw.rect(surf, lighten(body, 35), (2, 7, TILE-4, 7))   # крышка
        pygame.draw.line(surf, darken(body, 45), (2, 14), (TILE-2, 14), 2)
        for bx2 in (4, TILE-7):  # металлические полосы
            pygame.draw.rect(surf, (90, 92, 100), (bx2, 7, 3, TILE-9))
            pygame.draw.line(surf, (140, 142, 150), (bx2, 7), (bx2, TILE-3), 1)
        pygame.draw.rect(surf, (222, 180, 70), (TILE//2-3, 13, 6, 8))
        pygame.draw.rect(surf, (170, 130, 40), (TILE//2-3, 13, 6, 8), 1)
        pygame.draw.circle(surf, (60, 40, 20), (TILE//2, 16), 1)
        pygame.draw.line(surf, lighten(body, 55), (3, 8), (TILE-4, 8), 1)
    elif bid == TORCH:
        cx3 = TILE // 2
        # ореол свечения (полупрозрачный, на SRCALPHA)
        pygame.draw.circle(surf, (255, 140, 40, 60), (cx3, 8), 11)
        pygame.draw.circle(surf, (255, 180, 60, 80), (cx3, 8), 8)
        # деревянная рукоятка с объёмом
        pygame.draw.rect(surf, (92, 62, 36), (cx3 - 2, 11, 5, TILE - 12))
        pygame.draw.line(surf, (150, 105, 62), (cx3 - 2, 11), (cx3 - 2, TILE - 2), 1)
        pygame.draw.line(surf, (58, 38, 22), (cx3 + 2, 11), (cx3 + 2, TILE - 2), 1)
        # обмотка головки + тлеющий слой
        pygame.draw.rect(surf, (64, 42, 24), (cx3 - 3, 10, 7, 4))
        pygame.draw.rect(surf, (255, 140, 45), (cx3 - 3, 12, 7, 3))
        for i in range(3):
            px(cx3 - 2 + i * 2, 13, (255, 215, 110), 1)
        # пламя-слеза из трёх слоёв
        pygame.draw.polygon(surf, (255, 110, 20),
                            [(cx3, 0), (cx3 + 4, 7), (cx3 + 3, 12), (cx3 - 3, 12), (cx3 - 4, 7)])
        pygame.draw.polygon(surf, (255, 185, 55),
                            [(cx3, 2), (cx3 + 3, 8), (cx3 + 2, 12), (cx3 - 2, 12), (cx3 - 3, 8)])
        pygame.draw.polygon(surf, (255, 245, 185),
                            [(cx3, 4), (cx3 + 1, 9), (cx3, 12), (cx3 - 1, 9)])
        for _ in range(2):  # искры
            px(cx3 + rng.randint(-3, 3), rng.randint(0, 2), (255, 230, 130), 1)
    elif bid == GLASS:
        surf.fill((168, 205, 235, 70))
        pygame.draw.rect(surf, (185, 215, 245), (0, 0, TILE, TILE), 2)
        pygame.draw.line(surf, (235, 248, 255), (4, TILE-6), (TILE-8, 4), 2)
        pygame.draw.line(surf, (220, 240, 255), (9, TILE-5), (TILE-4, 9), 1)
        px(TILE-6, TILE-6, WHITE, 2); px(TILE-7, TILE-6, (240, 250, 255), 1)
    elif bid == BRICK:
        mortar = (86, 52, 40)
        for row, y in enumerate(range(0, TILE, 8)):
            offset = 8 if row % 2 else 0
            pygame.draw.line(surf, mortar, (0, y), (TILE, y), 1)
            for x in range(offset % 16, TILE + 16, 16):
                pygame.draw.line(surf, mortar, (x % TILE, y), (x % TILE, y+8), 1)
            for x in range(offset % 16, TILE, 16):
                shade = rng.randint(-14, 12)
                face = lighten(color, shade) if shade > 0 else darken(color, -shade)
                bx2 = (x + 1) % TILE
                pygame.draw.rect(surf, face, (bx2, y+1, 14, 7))
                pygame.draw.line(surf, lighten(face, 20), (bx2, y+1), (bx2+13, y+1), 1)
                if rng.random() < 0.3:
                    px((x + rng.randint(2, 12)) % TILE, y + rng.randint(2, 6), mortar, 1)
    elif bid == SANDSTONE:
        # слоистый песчаник: горизонтальные пласты разной светлоты + крапинки
        for row in range(4):
            yy = row * 7 + 1
            shade = lighten(color, (14, -10, 6, -12)[row])
            pygame.draw.line(surf, shade, (0, yy), (TILE, yy), 2)
        for _ in range(10):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), darken(color, rng.randint(15, 35)), 1)
        for _ in range(5):
            px(rng.randint(1, TILE-2), rng.randint(1, TILE-2), lighten(color, rng.randint(15, 30)), 1)
        crack(rng.randint(2, TILE-6), rng.randint(3, TILE-8), rng.randint(3, 5), darken(color, 45))
    elif bid == JUNGLE_BRICK:
        mortar = (34, 72, 44)
        for row, y in enumerate(range(0, TILE, 8)):
            offset = 8 if row % 2 else 0
            pygame.draw.line(surf, mortar, (0, y), (TILE, y), 1)
            for x in range(offset % 16, TILE + 16, 16):
                pygame.draw.line(surf, mortar, (x % TILE, y), (x % TILE, y + 8), 1)
            for x in range(offset % 16, TILE, 16):
                shade = rng.randint(-16, 14)
                face = lighten(color, shade) if shade > 0 else darken(color, -shade)
                bx2 = (x + 1) % TILE
                pygame.draw.rect(surf, face, (bx2, y + 1, 14, 7))
                pygame.draw.line(surf, lighten(face, 18), (bx2, y + 1), (bx2 + 13, y + 1), 1)
                if rng.random() < 0.3:
                    px((x + rng.randint(2, 12)) % TILE, y + rng.randint(2, 6), mortar, 1)
        if rng.random() < 0.5:  # мох на мшистых плитах храма
            for _ in range(6):
                px(rng.randint(1, TILE-3), rng.randint(1, TILE-3), (40, 180, 60), 2)
    elif bid == SPIKE:
        # металлические шипы-ловушка: три треугольных зуба на тёмной подошве
        surf.fill((0, 0, 0, 0))
        pygame.draw.rect(surf, (60, 62, 70), (0, TILE-5, TILE, 5))
        pygame.draw.line(surf, (95, 98, 110), (0, TILE-5), (TILE, TILE-5), 1)
        for i, sx3 in enumerate((4, 12, 20)):
            tip = TILE - 10 if i == 1 else TILE - 7
            pygame.draw.polygon(surf, darken(color, 25),
                                [(sx3 - 4, TILE - 5), (sx3 + 4, TILE - 5), (sx3, tip)])
            pygame.draw.polygon(surf, color,
                                [(sx3 - 2, TILE - 5), (sx3 + 3, TILE - 5), (sx3 + 1, tip)])
            pygame.draw.line(surf, lighten(color, 60), (sx3, tip), (sx3 - 2, TILE - 5), 1)
    elif bid == WATER:
        for y in range(TILE):
            w = (int(3*math.sin(y*0.4)) + int(2*math.cos(y*0.7)))
            pygame.draw.line(surf, (40 + w*4, 90 + w*4, 200 + w*4), (0, y), (TILE, y))
        for _ in range(3):
            pygame.draw.line(surf, (120, 170, 235), (rng.randint(0, TILE-8), rng.randint(2, TILE-2)),
                             (rng.randint(8, TILE-1), rng.randint(2, TILE-2)), 1)
    elif bid == LAVA:
        for y in range(TILE):
            w = (int(4*math.sin(y*0.5)) + int(3*math.cos(y*0.8)))
            pygame.draw.line(surf, (255, 100 + w*5, 20 + w*3), (0, y), (TILE, y))
        for _ in range(3):
            pygame.draw.circle(surf, (255, 220, 100), (rng.randint(4, TILE-4), rng.randint(4, TILE-4)), 2)
        for _ in range(4):
            px(rng.randint(2, TILE-3), rng.randint(2, TILE-3), (180, 40, 10), 1)
    elif bid == LANTERN:
        # металлический каркас + тёплое стекло + кольцо подвеса
        pygame.draw.circle(surf, (150, 150, 160), (TILE//2, 3), 3, 2)
        pygame.draw.rect(surf, (60, 60, 68), (TILE//2-8, 5, 16, 24))
        pygame.draw.rect(surf, (95, 95, 105), (TILE//2-6, 7, 12, 20))
        pygame.draw.rect(surf, (255, 210, 120), (TILE//2-4, 10, 8, 14))
        pygame.draw.rect(surf, (255, 245, 190), (TILE//2-2, 13, 4, 8))
        pygame.draw.line(surf, (40, 40, 46), (TILE//2-8, 5), (TILE//2+8, 5), 1)
        pygame.draw.line(surf, (40, 40, 46), (TILE//2-8, 28), (TILE//2+8, 28), 1)
        px(TILE//2-3, 10, WHITE, 1)
    elif bid == BED:
        pygame.draw.rect(surf, (105, 72, 42), (0, TILE//2, TILE, TILE//2))
        pygame.draw.line(surf, (70, 48, 26), (0, TILE-6), (TILE, TILE-6), 1)
        pygame.draw.rect(surf, (30, 32, 42), (2, TILE//2+2, TILE-4, TILE//2-6), 1)
        pygame.draw.rect(surf, color, (0, TILE//2-5, TILE, 9))
        pygame.draw.line(surf, lighten(color, 40), (0, TILE//2-5), (TILE, TILE//2-5), 1)
        pygame.draw.line(surf, darken(color, 35), (0, TILE//2+2), (TILE, TILE//2+2), 1)
        pygame.draw.rect(surf, (240, 240, 245), (2, TILE//2-7, 13, 7))
        pygame.draw.rect(surf, (215, 218, 228), (2, TILE//2-7, 13, 7), 1)
        px(5, TILE//2-4, (200, 205, 215), 1)
    elif bid == DOOR:
        pygame.draw.rect(surf, color, (2, 2, TILE-4, TILE-4))
        pygame.draw.rect(surf, darken(color, 40), (2, 2, TILE-4, TILE-4), 2)
        # филёнки
        pygame.draw.rect(surf, darken(color, 28), (6, 6, TILE-12, 11))
        pygame.draw.rect(surf, darken(color, 28), (6, TILE-18, TILE-12, 11))
        pygame.draw.line(surf, lighten(color, 25), (6, 6), (TILE-6, 6), 1)
        pygame.draw.line(surf, lighten(color, 25), (6, TILE-18), (TILE-6, TILE-18), 1)
        pygame.draw.circle(surf, (205, 180, 90), (TILE-8, TILE//2), 2)
        px(TILE-9, TILE//2-1, (235, 215, 130), 1)
        for hy in (7, TILE-9):  # петли
            pygame.draw.rect(surf, (120, 122, 130), (3, hy, 3, 4))

    try:
        surf = surf.convert_alpha()
    except Exception:
        pass
    _block_cache[key] = surf
    return surf

# ==================== ИКОНКИ ПРЕДМЕТОВ ====================
_item_cache = {}

def draw_item_icon(surf, iid, x, y, size=32):
    key = (iid, size)
    if key in _item_cache:
        surf.blit(_item_cache[key], (x, y)); return
    icon = pygame.Surface((size, size), pygame.SRCALPHA)
    _draw_icon(icon, iid, size); _item_cache[key] = icon
    surf.blit(icon, (x, y))

def _draw_icon(s, iid, size):
    cx, cy = size//2, size//2
    info = ITEMS.get(iid, BLOCKS.get(iid, {}))
    col = info.get('color') or GRAY
    typ = info.get('type', '')
    def L(c, a=50): return lighten(c, a)
    def D(c, a=50): return darken(c, a)

    if iid in BLOCKS:
        tex = get_block_surface(iid, col, {'l':True,'r':True,'t':True,'b':True})
        s.blit(pygame.transform.smoothscale(tex, (size-4, size-4)), (2, 2))
        pygame.draw.rect(s, D(col, 50), (2, 2, size-4, size-4), 1)
        return

    if typ == 'sword':
        # террария-стиль: длинный диагональный клинок (остриё вверх-вправо), гарда, рукоять
        pad = 3
        x0, y0 = pad, size - pad                    # помель рукояти (низ-лево)
        x1, y1 = size - pad, pad                    # остриё (верх-право)
        ln = math.hypot(x1 - x0, y0 - y1)
        ux, uy = (x1 - x0) / ln, (y1 - y0) / ln     # вдоль клинка
        nx_, ny_ = -uy, ux                          # перпендикуляр
        grip_len = max(4, size * 0.16)
        bx0, by0 = x0 + ux * grip_len, y0 + uy * grip_len      # основание клинка (у гарды)
        bw = max(2.4, size * 0.095)                 # полутолщина клинка
        # клинок сужается к острию
        pygame.draw.polygon(s, D(col, 30), [
            (bx0 + nx_ * bw, by0 + ny_ * bw),
            (x1 - ux * 1.5, y1 - uy * 1.5),
            (x1, y1),
            (bx0 - nx_ * bw, by0 - ny_ * bw)])
        pygame.draw.polygon(s, col, [
            (bx0 + nx_ * bw * 0.55, by0 + ny_ * bw * 0.55),
            (x1 - ux * 1.0, y1 - uy * 1.0),
            (bx0 - nx_ * bw * 0.55, by0 - ny_ * bw * 0.55)])
        pygame.draw.line(s, L(col, 85), (bx0 + nx_ * bw * 0.7, by0 + ny_ * bw * 0.7), (x1, y1), 1)
        pygame.draw.line(s, L(col, 40), (bx0 + nx_ * bw * 0.2, by0 + ny_ * bw * 0.2),
                         (x1 - ux * (bw * 1.6), y1 - uy * (bw * 1.6)), 1)
        # гарда поперёк
        gx1, gy1 = bx0 + nx_ * (bw + 2.5), by0 + ny_ * (bw + 2.5)
        gx2, gy2 = bx0 - nx_ * (bw + 2.5), by0 - ny_ * (bw + 2.5)
        pygame.draw.line(s, (190, 165, 60), (gx1, gy1), (gx2, gy2), 3)
        pygame.draw.line(s, (145, 122, 40), ((gx1 + gx2) / 2, (gy1 + gy2) / 2), (gx2, gy2), 1)
        pygame.draw.circle(s, (210, 190, 60), (int(gx1), int(gy1)), 1)
        pygame.draw.circle(s, (210, 190, 60), (int(gx2), int(gy2)), 1)
        # рукоять с обмоткой + помель
        pygame.draw.line(s, (95, 60, 30), (x0 + ux * grip_len, y0 + uy * grip_len), (bx0, by0), 4)
        for i in (0.25, 0.55, 0.8):
            px_ = x0 + ux * grip_len * i; py_ = y0 + uy * grip_len * i
            pygame.draw.line(s, (70, 44, 20), (px_ + nx_ * 2, py_ + ny_ * 2), (px_ - nx_ * 2, py_ - ny_ * 2), 1)
        pygame.draw.circle(s, (200, 40, 40), (int(x0), int(y0)), 3)
        pygame.draw.circle(s, (255, 120, 110), (int(x0) - 1, int(y0) - 1), 1)

    elif typ == 'pick':
        pygame.draw.rect(s, (140, 90, 45), (cx - 2, cy - 2, 4, size - cy - 2))
        pygame.draw.line(s, (100, 60, 25), (cx + 1, cy - 2), (cx + 1, size - 3), 1)
        pygame.draw.line(s, (180, 130, 80), (cx - 2, cy - 2), (cx - 2, size - 3), 1)
        head_y = cy - 6
        for w in range(4):
            off = w - 1.5
            pygame.draw.arc(s, D(col, 30), (cx-13+off, head_y-4+off, 26-off*2, 14-off), 0.1, 3.1, 1)
        pygame.draw.arc(s, col, (cx-12, head_y-3, 24, 12), 0.2, 3.0, 2)
        pygame.draw.arc(s, L(col, 70), (cx-11, head_y-2, 22, 10), 0.3, 1.4, 1)
        pygame.draw.polygon(s, col, [(cx-12, head_y+2), (cx-14, head_y+7), (cx-10, head_y+5)])
        pygame.draw.polygon(s, col, [(cx+12, head_y+2), (cx+14, head_y+7), (cx+10, head_y+5)])
        pygame.draw.circle(s, L(col, 90), (cx, head_y), 2)

    elif typ == 'bow':
        for w in range(3):
            off = w - 1
            pygame.draw.arc(s, (col if w==1 else (L(col,30) if w==0 else D(col,30))),
                            (cx-11+off, cy-14, 22, 28), -1.4, 1.4, 1)
        pygame.draw.line(s, (230, 220, 200), (cx-8, cy-12), (cx-8, cy+12), 1)
        pygame.draw.line(s, (150, 120, 80), (cx-10, cy), (cx+9, cy), 2)
        pygame.draw.polygon(s, (200, 200, 200), [(cx+9, cy-2), (cx+9, cy+2), (cx+12, cy)])

    elif typ == 'ammo':
        for i in range(3):
            ax = cx - 6 + i*6
            pygame.draw.line(s, (160, 140, 100), (ax, cy-8), (ax, cy+6), 2)
            pygame.draw.polygon(s, (200, 200, 200), [(ax-2, cy-8), (ax+2, cy-8), (ax, cy-11)])

    elif typ == 'staff':
        pygame.draw.line(s, (90, 60, 30), (cx-5, size-3), (cx+2, 10), 3)
        pygame.draw.circle(s, col, (cx+2, 8), 7)
        pygame.draw.circle(s, L(col, 50), (cx+2, 8), 5)
        pygame.draw.circle(s, WHITE, (cx, 6), 1)

    elif typ == 'book':
        pygame.draw.rect(s, D(col, 40), (cx-8, cy-9, 16, 18), border_radius=2)
        pygame.draw.rect(s, col, (cx-7, cy-8, 14, 16), border_radius=2)
        pygame.draw.rect(s, D(col, 60), (cx-8, cy-9, 2, 18))
        for i in range(3):
            pygame.draw.line(s, (240, 230, 200), (cx-5, cy-7+i*4), (cx+6, cy-7+i*4), 1)

    elif typ == 'consumable':
        pygame.draw.rect(s, (140, 100, 60), (cx-3, cy-13, 6, 3))
        pygame.draw.rect(s, (220, 220, 240), (cx-2, cy-10, 4, 5))
        pygame.draw.ellipse(s, (220, 220, 240), (cx-8, cy-6, 16, 16))
        pygame.draw.ellipse(s, col, (cx-6, cy-2, 12, 10))
        pygame.draw.ellipse(s, (255, 255, 255), (cx-5, cy, 3, 5))

    elif typ == 'coin':
        pygame.draw.circle(s, D(col, 30), (cx, cy + 1), 10)
        pygame.draw.circle(s, col, (cx, cy), 10)
        pygame.draw.circle(s, L(col, 70), (cx, cy), 10, 1)
        pygame.draw.circle(s, L(col, 90), (cx - 3, cy - 3), 3)
        pygame.draw.circle(s, D(col, 40), (cx, cy), 5, 1)

    elif typ == 'bucket':
        fill = info.get('fill')
        if fill:
            liq = (60, 110, 230) if fill == 'water' else (255, 110, 30)
            pygame.draw.rect(s, liq, (cx - 7, cy - 9, 14, 5))
            pygame.draw.rect(s, L(liq, 60), (cx - 6, cy - 9, 12, 2))
        pygame.draw.polygon(s, D(col, 30), [(cx - 9, cy - 4), (cx + 9, cy - 4), (cx + 6, cy + 10), (cx - 6, cy + 10)])
        pygame.draw.polygon(s, col, [(cx - 8, cy - 4), (cx + 8, cy - 4), (cx + 5, cy + 9), (cx - 5, cy + 9)])
        pygame.draw.arc(s, D(col, 20), (cx - 8, cy - 12, 16, 10), 3.4, 6.1, 1)

    elif typ == 'mat' and iid in (IRON_INGOT, COPPER_INGOT, GOLD_INGOT, COBALT_BAR, MYTHRIL_BAR, ADAMANTITE_BAR):
        pygame.draw.polygon(s, D(col, 50), [(cx-12, cy+7), (cx-9, cy-3), (cx-3, cy+1), (cx-5, cy+8)])
        pygame.draw.polygon(s, D(col, 25), [(cx-5, cy+8), (cx-3, cy+1), (cx+6, cy+1), (cx+5, cy+8)])
        pygame.draw.polygon(s, col, [(cx-9, cy-3), (cx-3, cy-7), (cx+6, cy-7), (cx+9, cy-3),
                                     (cx+6, cy+1), (cx-3, cy+1)])
        pygame.draw.polygon(s, L(col, 60), [(cx-3, cy-7), (cx+6, cy-7), (cx+9, cy-3), (cx+2, cy-3)])
        pygame.draw.line(s, WHITE, (cx-2, cy-5), (cx+4, cy-5), 1)

    elif typ == 'mat':
        pts = [(cx, cy-11), (cx+8, cy-5), (cx+9, cy+3), (cx+3, cy+10), (cx-3, cy+10), (cx-9, cy+3), (cx-8, cy-5)]
        pygame.draw.polygon(s, col, pts)
        pygame.draw.polygon(s, L(col, 70), [(cx, cy-11), (cx+8, cy-5), (cx+3, cy-2), (cx-2, cy-5)])
        pygame.draw.line(s, WHITE, (cx, cy-9), (cx+4, cy-5), 1)

    elif typ == 'summon':
        pygame.draw.ellipse(s, (200, 180, 220), (cx-11, cy-8, 22, 16))
        pygame.draw.ellipse(s, WHITE, (cx-8, cy-6, 16, 12))
        pygame.draw.circle(s, (120, 20, 60), (cx, cy), 5)
        pygame.draw.circle(s, BLACK, (cx, cy), 3)

    elif typ == 'armor_helm':
        pygame.draw.ellipse(s, col, (cx-11, cy-9, 22, 16))
        pygame.draw.ellipse(s, L(col, 60), (cx-9, cy-8, 14, 6))
        pygame.draw.rect(s, BLACK, (cx-9, cy-2, 18, 5))
        pygame.draw.line(s, L(col, 70), (cx, cy-9), (cx, cy-4), 2)
        pygame.draw.rect(s, D(col, 30), (cx-10, cy+3, 3, 7))
        pygame.draw.rect(s, D(col, 30), (cx+7, cy+3, 3, 7))
        pygame.draw.rect(s, D(col, 30), (cx-10, cy+3, 20, 2))

    elif typ == 'armor_chest':
        pygame.draw.polygon(s, col, [(cx-12, cy-7), (cx-9, cy-11), (cx+9, cy-11), (cx+12, cy-7),
                                     (cx+12, cy+11), (cx-12, cy+11)])
        pygame.draw.ellipse(s, D(col, 20), (cx-14, cy-8, 6, 8))
        pygame.draw.ellipse(s, D(col, 20), (cx+8, cy-8, 6, 8))
        pygame.draw.ellipse(s, BLACK, (cx-4, cy-11, 8, 4))
        pygame.draw.line(s, D(col, 50), (cx, cy-8), (cx, cy+11), 1)
        for row in range(4):
            for col_i in range(5):
                pygame.draw.circle(s, L(col, 50), (cx - 8 + col_i*4, cy - 4 + row*4), 1)

    elif typ == 'armor_legs':
        pygame.draw.rect(s, D(col, 40), (cx-9, cy-10, 18, 4))
        pygame.draw.polygon(s, col, [(cx-9, cy-6), (cx-1, cy-6), (cx-2, cy+11), (cx-9, cy+11)])
        pygame.draw.polygon(s, col, [(cx+1, cy-6), (cx+9, cy-6), (cx+9, cy+11), (cx+2, cy+11)])

    elif typ == 'acc':
        if iid == HERMES_BOOTS:
            pygame.draw.polygon(s, col, [(cx-7, cy-3), (cx+5, cy-3), (cx+7, cy+4), (cx-7, cy+4)])
            pygame.draw.polygon(s, WHITE, [(cx-7, cy-3), (cx-12, cy-8), (cx-8, cy-3)])
            pygame.draw.polygon(s, WHITE, [(cx+5, cy-3), (cx+10, cy-8), (cx+6, cy-3)])
        elif iid == CLOUD_IN_A_BOTTLE:
            pygame.draw.rect(s, (180, 200, 220), (cx-4, cy-11, 8, 4))
            pygame.draw.ellipse(s, (220, 230, 240), (cx-8, cy-6, 16, 15))
            pygame.draw.ellipse(s, col, (cx-6, cy-2, 12, 9))
        elif iid == MANA_FLOWER:
            for a in range(6):
                ang = a * math.pi/3
                pygame.draw.circle(s, col, (cx + int(math.cos(ang)*6), cy + int(math.sin(ang)*6)), 3)
            pygame.draw.circle(s, YELLOW, (cx, cy), 3)
        elif iid == NIGHT_VISION:
            pygame.draw.rect(s, col, (cx-9, cy-5, 18, 10), border_radius=3)
            pygame.draw.circle(s, (20, 20, 40), (cx-4, cy), 4)
            pygame.draw.circle(s, (20, 20, 40), (cx+4, cy), 4)
        else:
            # универсальный амулет-трофей с босса
            pygame.draw.line(s, D(col, 30), (cx-6, cy-10), (cx+6, cy-10), 2)
            pygame.draw.circle(s, col, (cx, cy + 2), 8)
            pygame.draw.circle(s, L(col, 80), (cx - 2, cy - 1), 3)
            pygame.draw.circle(s, D(col, 40), (cx, cy + 2), 8, 1)

    elif typ == 'pet':
        pygame.draw.ellipse(s, col, (cx-10, cy-5, 20, 14))
        pygame.draw.ellipse(s, L(col, 40), (cx-7, cy-3, 14, 10))
        pygame.draw.circle(s, WHITE, (cx-4, cy+1), 3)
        pygame.draw.circle(s, WHITE, (cx+4, cy+1), 3)
        pygame.draw.circle(s, BLACK, (cx-4, cy+1), 1)
        pygame.draw.circle(s, BLACK, (cx+4, cy+1), 1)

    else:
        pygame.draw.rect(s, col, (cx-8, cy-8, 16, 16), border_radius=3)

# ==================== РЕЦЕПТЫ ====================
RECIPES = [
    {'in':[(WOOD,1)], 'out':(PLANKS,4), 'name':'Доски x4'},
    {'in':[(PLANKS,8)], 'out':(WORKBENCH,1), 'name':'Верстак'},
    {'in':[(PLANKS,6)], 'out':(CHEST,1), 'name':'Сундук'},
    {'in':[(WOOD,1),(COAL,1)], 'out':(TORCH,4), 'name':'Факелы x4'},
    {'in':[(STONE,8)], 'out':(FURNACE,1), 'name':'Печь'},
    {'in':[(IRON_INGOT,5)], 'out':(ANVIL,1), 'name':'Наковальня','station':'furnace'},
    {'in':[(WOOD,7)], 'out':(WOOD_SWORD,1), 'name':'Дерев. меч'},
    {'in':[(WOOD,3),(STONE,4)], 'out':(STONE_SWORD,1), 'name':'Камен. меч'},
    {'in':[(WOOD,3)], 'out':(WOOD_PICK,1), 'name':'Дерев. кирка'},
    {'in':[(WOOD,2),(STONE,3)], 'out':(STONE_PICK,1), 'name':'Камен. кирка'},
    {'in':[(WOOD,2),(IRON_INGOT,3)], 'out':(IRON_SWORD,1), 'name':'Желез. меч','station':'anvil'},
    # особые мечи из материалов биомов (не только из руд)
    {'in':[(GEL,15),(IRON_INGOT,3)], 'out':(SLIME_SWORD,1), 'name':'Слизневый меч'},
    {'in':[(SNOW,20),(GEL,5)], 'out':(SNOW_SWORD,1), 'name':'Ледяной меч'},
    {'in':[(MEAT,12),(IRON_INGOT,4)], 'out':(FLESH_SWORD,1), 'name':'Мясной меч'},
    {'in':[(BONE,10),(WOOD,4)], 'out':(BONE_SWORD,1), 'name':'Костяной меч','station':'anvil'},
    {'in':[(FIBER,14),(GEL,4)], 'out':(JUNGLE_SWORD,1), 'name':'Джунглевый меч'},
    {'in':[(CRYSTAL_SHARD,8),(GOLD_INGOT,5)], 'out':(CRYSTAL_SWORD,1), 'name':'Кристальный меч','station':'anvil'},
    {'in':[(HELL_STONE,12),(OBSIDIAN,4)], 'out':(HELL_SWORD,1), 'name':'Адский меч','station':'anvil'},
    {'in':[(METEOR,10),(IRON_INGOT,4)], 'out':(METEOR_SWORD,1), 'name':'Метеоритовый меч','station':'anvil'},
    {'in':[(STAFF,1),(STAR,5),(GOLD_INGOT,2)], 'out':(STAR_STAFF,1), 'name':'Звёздный посох','station':'anvil'},
    {'in':[(BONE,8),(MEAT,6),(FIBER,3)], 'out':(WORM_SUMMON,1), 'name':'Пища червя','station':'anvil'},
    {'in':[(WOOD,2),(IRON_INGOT,3)], 'out':(IRON_PICK,1), 'name':'Желез. кирка','station':'anvil'},
    {'in':[(WOOD,5),(FIBER,3)], 'out':(BOW,1), 'name':'Лук'},
    {'in':[(WOOD,1),(STONE,1)], 'out':(ARROW,20), 'name':'Стрелы x20'},
    {'in':[(COPPER_ORE,1)], 'out':(COPPER_INGOT,1), 'name':'Плавка меди','station':'furnace'},
    {'in':[(IRON_ORE,1)], 'out':(IRON_INGOT,1), 'name':'Плавка железа','station':'furnace'},
    {'in':[(GOLD_ORE,1)], 'out':(GOLD_INGOT,1), 'name':'Плавка золота','station':'furnace'},
    {'in':[(MUSHROOM,2),(FIBER,1)], 'out':(HEALTH_POTION,1), 'name':'Зелье лечения'},
    {'in':[(MUSHROOM,1),(CRYSTAL_SHARD,1)], 'out':(MANA_POTION,1), 'name':'Зелье маны'},
    {'in':[(COPPER_INGOT,5)], 'out':(COPPER_HELM,1), 'name':'Медный шлем','station':'anvil'},
    {'in':[(COPPER_INGOT,8)], 'out':(COPPER_CHEST,1), 'name':'Медная кольчуга','station':'anvil'},
    {'in':[(COPPER_INGOT,6)], 'out':(COPPER_LEGS,1), 'name':'Медные штаны','station':'anvil'},
    {'in':[(IRON_INGOT,6)], 'out':(IRON_HELM,1), 'name':'Железный шлем','station':'anvil'},
    {'in':[(IRON_INGOT,10)], 'out':(IRON_CHEST,1), 'name':'Желез. кольчуга','station':'anvil'},
    {'in':[(IRON_INGOT,8)], 'out':(IRON_LEGS,1), 'name':'Желез. штаны','station':'anvil'},
    {'in':[(GOLD_INGOT,6)], 'out':(GOLD_HELM,1), 'name':'Золотой шлем','station':'anvil'},
    {'in':[(GOLD_INGOT,10)], 'out':(GOLD_CHEST,1), 'name':'Золот. кольчуга','station':'anvil'},
    {'in':[(GOLD_INGOT,8)], 'out':(GOLD_LEGS,1), 'name':'Золот. штаны','station':'anvil'},
    {'in':[(DIAMOND,6)], 'out':(DIAMOND_HELM,1), 'name':'Алмазный шлем','station':'anvil'},
    {'in':[(DIAMOND,10)], 'out':(DIAMOND_CHEST,1), 'name':'Алмаз. кольчуга','station':'anvil'},
    {'in':[(DIAMOND,8)], 'out':(DIAMOND_LEGS,1), 'name':'Алмаз. штаны','station':'anvil'},
    {'in':[(OBSIDIAN,8)], 'out':(OBSIDIAN_HELM,1), 'name':'Обсид. шлем','station':'anvil'},
    {'in':[(OBSIDIAN,12)], 'out':(OBSIDIAN_CHEST,1), 'name':'Обсид. кольчуга','station':'anvil'},
    {'in':[(OBSIDIAN,10)], 'out':(OBSIDIAN_LEGS,1), 'name':'Обсид. штаны','station':'anvil'},
    {'in':[(IRON_INGOT,5),(FIBER,3)], 'out':(HERMES_BOOTS,1), 'name':'Боты Гермеса','station':'anvil'},
    {'in':[(GLASS,5),(FIBER,2)], 'out':(CLOUD_IN_A_BOTTLE,1), 'name':'Облако','station':'anvil'},
    {'in':[(IRON_INGOT,3)], 'out':(BUCKET,1), 'name':'Ведро','station':'anvil'},
    {'in':[(GEL,8),(HEALTH_POTION,2)], 'out':(PET_SLIME,1), 'name':'Питомец-слизень'},
    {'in':[(RUBY,5),(BONE,3),(GEL,3)], 'out':(EYE_SUMMON,1), 'name':'Глаз Ктулху','station':'anvil'},
    {'in':[(BONE,10),(GEL,5)], 'out':(SKELETRON_SUMMON,1), 'name':'Череп','station':'anvil'},
    {'in':[(GEL,10),(GOLD_INGOT,3)], 'out':(SLIME_CROWN,1), 'name':'Корона слизня','station':'anvil'},
    {'in':[(MEAT,10),(RUBY,3),(GEL,5)], 'out':(FLESH_DOLL,1), 'name':'Кукла плоти','station':'anvil'},
    {'in':[(COBALT_ORE,1)], 'out':(COBALT_BAR,1), 'name':'Плавка кобальта','station':'furnace'},
    {'in':[(MYTHRIL_ORE,1)], 'out':(MYTHRIL_BAR,1), 'name':'Плавка митрила','station':'furnace'},
    {'in':[(ADAMANTITE_ORE,1)], 'out':(ADAMANTITE_BAR,1), 'name':'Плавка адамантита','station':'furnace'},
    {'in':[(SAND,4),(COAL,1)], 'out':(GLASS,2), 'name':'Стекло','station':'furnace'},
    {'in':[(SAND,4),(GEL,1)], 'out':(BRICK,2), 'name':'Кирпич','station':'furnace'},
]

# ==================== НАСТРОЙКИ ====================
DEFAULT_BINDINGS = {
    'left': pygame.K_a, 'right': pygame.K_d, 'jump': pygame.K_SPACE,
    'down': pygame.K_s, 'inventory': pygame.K_e, 'craft': pygame.K_c,
    'stats': pygame.K_TAB, 'use': pygame.K_q, 'interact': pygame.K_z,
    'drop': pygame.K_x, 'save': pygame.K_F5, 'load': pygame.K_F9,
    'pause': pygame.K_ESCAPE, 'map': pygame.K_m,
}
BINDING_LABELS = {
    'left':'Движение влево','right':'Движение вправо','jump':'Прыжок',
    'down':'Спуск вниз','inventory':'Инвентарь','craft':'Крафт',
    'stats':'Статистика','use':'Использовать','interact':'NPC',
    'drop':'Выбросить','save':'Сохранить','load':'Загрузить',
    'pause':'Пауза / Меню','map':'Карта',
}

class Settings:
    QUALITY_LABELS = {0: 'Мало', 1: 'Средне', 2: 'Много'}
    LIGHT_LABELS = {0: 'Низкое', 1: 'Среднее', 2: 'Высокое'}
    DIST_LABELS = {0: 'Близко', 1: 'Норма', 2: 'Далеко'}

    def __init__(self):
        self.bindings = dict(DEFAULT_BINDINGS)
        self.volume = 0.4
        self.ui_scale = 1.0
        self.particle_quality = 1   # 0 low, 1 mid, 2 high
        self.light_quality = 1     # 0 low, 1 mid, 2 high
        self.render_distance = 1   # 0 close, 1 normal, 2 far
        self.tutorial_done = False  # обучающие подсказки уже пройдены
        self.recent_servers = []   # недавние серверы для браузера
        self.load()
    def load(self):
        if os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE) as f: data = json.load(f)
                for k, v in data.get('bindings', {}).items():
                    if k in self.bindings and v is not None: self.bindings[k] = v
                self.volume = data.get('volume', 0.4)
                self.ui_scale = data.get('ui_scale', 1.0)
                self.particle_quality = int(data.get('particle_quality', 1))
                self.light_quality = int(data.get('light_quality', 1))
                self.render_distance = int(data.get('render_distance', 1))
                self.tutorial_done = bool(data.get('tutorial_done', False))
                rs = data.get('recent_servers', [])
                if isinstance(rs, list):
                    self.recent_servers = [str(x) for x in rs[:8]]
            except Exception: pass
    def save(self):
        try:
            with open(SETTINGS_FILE, 'w') as f:
                json.dump({
                    'bindings': self.bindings,
                    'volume': self.volume,
                    'ui_scale': self.ui_scale,
                    'particle_quality': self.particle_quality,
                    'light_quality': self.light_quality,
                    'render_distance': self.render_distance,
                    'tutorial_done': self.tutorial_done,
                    'recent_servers': self.recent_servers,
                }, f)
        except Exception: pass
    def key(self, action): return self.bindings.get(action, DEFAULT_BINDINGS.get(action))
    def key_name(self, action):
        k = self.key(action)
        if k is None: return "—"
        return pygame.key.name(k).upper()
    def bind(self, action, keycode):
        for a, k in list(self.bindings.items()):
            if k == keycode and a != action: self.bindings[a] = None
        self.bindings[action] = keycode; self.save()
    def cycle_quality(self, attr):
        cur = getattr(self, attr, 1)
        setattr(self, attr, (cur + 1) % 3)
        self.save()

# ==================== ЗВУК ====================
def mixer_rate():
    """Реальная частота микшера (для генерации звука)."""
    try:
        mi = pygame.mixer.get_init()
        if mi and mi[0]:
            return int(mi[0])
    except Exception:
        pass
    return 22050

def make_sound(mono_buf):
    """Sound из моно int16-буфера с подстройкой под конфиг микшера
    (частота и число каналов — иначе темп/тон «плывут»)."""
    try:
        mi = pygame.mixer.get_init()
        ch = int(mi[2]) if mi and len(mi) > 2 else 1
        if ch == 2:
            st = array.array('h')
            for v in mono_buf:
                st.append(v); st.append(v)
            return pygame.mixer.Sound(buffer=st.tobytes())
    except Exception:
        pass
    return pygame.mixer.Sound(buffer=mono_buf.tobytes())

class SoundManager:
    def __init__(self):
        self.enabled = AUDIO_OK; self.vol = 0.4; self.sounds = {}
        if self.enabled:
            try: self._gen()
            except Exception: self.enabled = False
    def _tone(self, f, d, v=0.3, wave='sine'):
        rate = mixer_rate()
        n = int(rate*d); buf = array.array('h'); amp = int(32767*v)
        for i in range(n):
            t = i/rate
            if wave == 'sine': val = math.sin(2*math.pi*f*t)
            elif wave == 'square': val = 1.0 if math.sin(2*math.pi*f*t) >= 0 else -1.0
            else: val = (t*f) % 1.0 * 2 - 1
            buf.append(int(amp * val * (1 - i/n)))
        return make_sound(buf)
    def _noise(self, d, v=0.3):
        n = int(mixer_rate()*d); buf = array.array('h'); amp = int(32767*v)
        for i in range(n): buf.append(int(amp * (random.random()*2-1) * (1 - i/n)**2))
        return make_sound(buf)
    def _melody(self, notes, dur=0.1, vol=0.2):
        buf = array.array('h'); amp = int(32767*vol); rate = mixer_rate()
        for freq in notes:
            n = int(rate*dur)
            for i in range(n):
                t = i/rate
                buf.append(int(amp * math.sin(2*math.pi*freq*t) * (1-i/n)))
        return make_sound(buf)
    def _gen(self):
        self.sounds['swing'] = self._tone(300, 0.08, 0.2, 'square')
        self.sounds['hit'] = self._tone(180, 0.1, 0.3, 'square')
        self.sounds['hurt'] = self._tone(120, 0.2, 0.35, 'square')
        self.sounds['break'] = self._noise(0.15, 0.2)
        self.sounds['place'] = self._tone(400, 0.06, 0.2)
        self.sounds['craft'] = self._tone(700, 0.12, 0.25)
        self.sounds['die'] = self._noise(0.3, 0.3)
        self.sounds['potion'] = self._melody([400, 500, 600, 800])
        self.sounds['ach'] = self._melody([523, 659, 784, 1047], 0.1, 0.3)
        self.sounds['levelup'] = self._melody([400, 500, 600, 700, 800, 1000], 0.08, 0.3)
        self.sounds['magic'] = self._melody([800, 1000, 1200, 900], 0.08, 0.2)
        self.sounds['arrow'] = self._tone(600, 0.06, 0.15, 'square')
        self.sounds['roar'] = self._noise(0.8, 0.5)
        self.sounds['boss_spawn'] = self._melody([100, 80, 60, 100, 80, 60], 0.15, 0.4)
        self.sounds['boss_die'] = self._melody([600, 400, 300, 200, 100], 0.2, 0.4)
        self.sounds['chest'] = self._melody([500, 700, 900], 0.08, 0.25)
        self.sounds['meteor'] = self._melody([900, 500, 220, 90], 0.16, 0.5)
        self.sounds['star'] = self._melody([1400, 1900], 0.09, 0.35)
        self.sounds['spike'] = self._melody([180, 120], 0.08, 0.3)
        self.sounds['buy'] = self._melody([500, 600, 700], 0.05, 0.2)
        for s in self.sounds.values(): s.set_volume(self.vol)
    def play(self, n):
        if self.enabled and n in self.sounds:
            try: self.sounds[n].play()
            except Exception: pass
    def set_volume(self, v):
        self.vol = max(0, min(1, v))
        for s in self.sounds.values(): s.set_volume(self.vol)
        if hasattr(music, 'set_volume'):
            music.set_volume(self.vol)
sounds = SoundManager()

# ==================== МУЗЫКА ПО БИОМАМ ====================
class BiomeMusic:
    """Быстрый процедурный эмбиент + кроссфейд. Генерация ленивая."""
    FADE_SEC = 2.5
    HOLD_SEC = 1.0
    def __init__(self):
        self.enabled = AUDIO_OK and pygame.mixer.get_init() is not None
        self.current = None
        self.pending = None
        self.pending_since = 0.0
        self.ch_a = None
        self.ch_b = None
        self.active = 'a'
        self.loops = {}
        self.specs = {}
        self.vol = 0.18
        self.xfade = None
        self._generating = set()
        self._lock = threading.Lock()
        self._played_snd = None
        if self.enabled:
            try:
                pygame.mixer.set_num_channels(max(18, pygame.mixer.get_num_channels()))
                self.ch_a = pygame.mixer.Channel(14)
                self.ch_b = pygame.mixer.Channel(15)
                # только спецификации — звук соберём при первом игрании
                self.specs = {
                    'menu':        (62, 'major', 80, 'calm'),
                    'forest':      (60, 'major', 76, 'calm'),
                    'desert':      (57, 'dorian', 70, 'calm'),
                    'snow':        (62, 'major', 64, 'bright'),
                    'jungle':      (55, 'pent', 84, 'bright'),
                    'crimson':     (52, 'phryg', 74, 'dark'),
                    'ocean':       (49, 'major', 58, 'calm'),
                    'underground': (48, 'minor', 62, 'mystic'),
                    'hell':        (45, 'phryg', 88, 'dark'),
                    'night':       (57, 'minor', 58, 'dark'),
                    'dungeon':     (44, 'minor', 60, 'mystic'),
                    'bloodmoon':   (50, 'phryg', 100, 'dark'),
                    'boss':        (45, 'minor', 150, 'intense'),
                }
            except Exception:
                self.enabled = False

    def _ensure(self, key):
        snd = self.loops.get(key)
        if snd is not None:
            return snd
        if key not in self.specs:
            key = 'forest'
        # 1) кэш на диске — мгновенный старт без лагов
        try:
            path = self._cache_path(key)
            if os.path.exists(path):
                snd = pygame.mixer.Sound(file=path)
                self.loops[key] = snd
                return snd
        except Exception:
            pass
        ph = self._placeholder()
        # 2) трек уже генерируется в фоне? — временный пад, потом незаметно подменится
        with self._lock:
            if key in self._generating:
                return ph
        # 3) фоновый воркер жив? — он сгенерирует сам, не блокируя игру
        if getattr(self, '_worker_alive', False):
            return ph
        # 4) воркер мёртв (треды недоступны) — крайний случай: синтез здесь
        with self._lock:
            if key in self._generating:
                return ph
            self._generating.add(key)
        try:
            root, mode, bpm, mood = self.specs.get(key, self.specs['forest'])
            duration, events = self._plan_track(root, mode, bpm, mood)
            buf = self._render_events(duration, events)
            snd = make_sound(buf)
            self.loops[key] = snd
            self._save_cache(key, buf)
        except Exception:
            snd = ph
            self.loops[key] = snd
        with self._lock:
            self._generating.discard(key)
        return snd

    def _placeholder(self):
        """Короткий тихий пад на время фоновой генерации темы."""
        ph = self.loops.get('_pad')
        if ph is None:
            ph = self._simple_pad(220.0)
            self.loops['_pad'] = ph
        return ph

    def _cache_path(self, key):
        """Файл кэша темы рядом с игрой (частота/каналы микшера в имени)."""
        rate, ch = 22050, 1
        try:
            mi = pygame.mixer.get_init()
            rate = int(mi[0]); ch = int(mi[2]) if mi and len(mi) > 2 else 1
        except Exception:
            pass
        d = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'music_cache')
        return os.path.join(d, f'{key}_{rate}_{ch}.wav')

    def _save_cache(self, key, buf):
        try:
            path = self._cache_path(key)
            mi = pygame.mixer.get_init()
            ch = int(mi[2]) if mi and len(mi) > 2 else 1
            rate = int(mi[0]) if mi else 22050
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with wave.open(path, 'wb') as w:
                w.setnchannels(ch); w.setsampwidth(2); w.setframerate(rate)
                if ch == 2:
                    st = array.array('h')
                    for v in buf:
                        st.append(v); st.append(v)
                    w.writeframes(st.tobytes())
                else:
                    w.writeframes(buf.tobytes())
        except Exception:
            pass  # кэш не критичен

    def preload(self, first_key=None):
        """Фоновая генерация треков по одному, с паузами между нотами, чтобы
        не душить FPS при первом запуске. Результат кэшируется в WAV —
        со второго запуска музыка подхватывается мгновенно.
        Главный поток НИКОГДА не синтезирует сам (только если воркер умер)."""
        if not self.enabled:
            return
        self._worker_alive = True
        def _worker():
            try:
                time.sleep(0.6)  # дать главному потоку запуститься
                order = list(self.specs.keys())
                if first_key in order:
                    order.remove(first_key); order.insert(0, first_key)
                for key in order:
                    if key in self.loops or key in self._generating:
                        continue
                    try:
                        path = self._cache_path(key)
                        if os.path.exists(path):
                            self.loops[key] = pygame.mixer.Sound(file=path)
                            continue
                        root, mode, bpm, mood = self.specs[key]
                        with self._lock:
                            self._generating.add(key)
                        try:
                            duration, events = self._plan_track(root, mode, bpm, mood)
                            buf = self._render_events(duration, events, bg=True)
                            snd = make_sound(buf)
                            self.loops[key] = snd
                            self._save_cache(key, buf)
                        finally:
                            with self._lock:
                                self._generating.discard(key)
                    except Exception:
                        pass
                    time.sleep(0.15)
            finally:
                self._worker_alive = False
        threading.Thread(target=_worker, daemon=True).start()

    def _simple_pad(self, f0, duration=3.0):
        rate = mixer_rate()
        n = int(rate * duration)
        buf = array.array('h')
        amp = 9000
        for i in range(n):
            t = i / rate
            edge = min(t / 0.3, (duration - t) / 0.3, 1.0)
            edge = max(0.0, min(1.0, edge))
            val = (
                math.sin(2 * math.pi * f0 * t) * 0.5
                + math.sin(2 * math.pi * f0 * 1.5 * t) * 0.25
                + math.sin(2 * math.pi * f0 * 2 * t) * 0.12
            )
            val *= 0.9 + 0.1 * math.sin(2 * math.pi * 0.3 * t)
            buf.append(int(amp * val * edge))
        return make_sound(buf)

    def _plan_track(self, root, mode='major', bpm=72, mood='calm'):
        """План трека без синтеза: 8 тактов → список событий.
        События: ('note', t0, dur, f, vol, timbre) / ('noise', t0, dur, vol, tone) / ('kick', t0, vol)."""
        scales = {
            'major': [0, 2, 4, 5, 7, 9, 11],
            'minor': [0, 2, 3, 5, 7, 8, 10],
            'dorian': [0, 2, 3, 5, 7, 9, 10],
            'pent': [0, 2, 4, 7, 9],
            'phryg': [0, 1, 3, 5, 7, 8, 10],
        }
        scale = scales.get(mode, scales['major'])
        slen = len(scale)
        rng = random.Random((root * 7349 + int(bpm) * 911 + sum(map(ord, mood)) * 337) & 0xFFFFFFFF)
        beat = 60.0 / max(40, min(200, bpm))
        bar_len = beat * 4.0
        bars = 8
        duration = bars * bar_len
        events = []

        def hz(midi):
            return 440.0 * (2 ** ((midi - 69) / 12.0))

        progs = {
            'calm':   [0, 4, 5, 3],
            'bright': [0, 3, 4, 4],
            'dark':   [0, 5, 3, 4],
            'mystic': [0, 3, 0, 6],
            'intense': [0, 5, 6, 4],
        }
        prog = progs.get(mood, progs['calm'])
        pad_vol = 0.10 if mood != 'intense' else 0.07
        bass_vol = 0.30
        arp_vol = 0.13
        lead_vol = 0.20

        # ритмические шаблоны мелодии: (доля_в_битах, длительность_в_битах)
        lead_rhythms = {
            'calm':   [(0.0, 2.0), (2.0, 1.0), (3.0, 1.0)],
            'bright': [(0.0, 1.0), (1.0, 1.0), (2.5, 0.5), (3.0, 1.0)],
            'dark':   [(0.0, 3.0), (3.5, 0.5)],
            'mystic': [(0.5, 1.5), (2.5, 1.0), (3.5, 0.5)],
            'intense': [(0.0, 0.5), (0.5, 0.5), (1.0, 1.0), (2.0, 0.5), (2.5, 0.5), (3.0, 1.0)],
        }
        lead_deg = 0

        for bar in range(bars):
            tcur = bar * bar_len
            deg = prog[bar % len(prog)]
            root_m = root + scale[deg % slen]
            ch = [scale[deg % slen], scale[(deg + 2) % slen], scale[(deg + 4) % slen]]
            # бас
            if mood == 'intense':
                for k8 in range(8):
                    oct_up = 12 if (k8 % 4 == 3) else 0
                    events.append(('note', tcur + k8 * beat * 0.5, beat * 0.45,
                                   hz(root_m - 24 + oct_up), bass_vol, 'bass'))
                events.append(('kick', tcur, 0.5))
                events.append(('kick', tcur + beat * 2, 0.42))
                events.append(('noise', tcur + beat, 0.09, 0.16, 180.0))   # снейр
                events.append(('noise', tcur + beat * 3, 0.09, 0.16, 180.0))
                for k8 in range(8):                          # хэты
                    events.append(('noise', tcur + k8 * beat * 0.5, 0.03, 0.06, 0.0))
            else:
                events.append(('note', tcur, bar_len * 0.96, hz(root_m - 24), bass_vol, 'bass'))
                events.append(('note', tcur + beat * 2, beat * 1.6, hz(root_m - 12), bass_vol * 0.5, 'bass'))
                if mood in ('dark', 'mystic'):
                    events.append(('kick', tcur, 0.22))
            # пэд-аккорд
            for off in ch:
                events.append(('note', tcur, bar_len * 1.02, hz(root + off), pad_vol, 'pad'))
            # арпеджио восьмыми
            if mood != 'intense':
                pat = [0, 2, 4, 2, 0, 4, 2, 4] if bar % 2 == 0 else [4, 2, 0, 2, 4, 2, 0, 2]
                for k8, stp in enumerate(pat):
                    d = (deg + stp) % slen
                    octv = 12 if (k8 % 4 == 2 and rng.random() < 0.5) else 0
                    events.append(('note', tcur + k8 * beat * 0.5, beat * 0.42,
                                   hz(root + scale[d] + octv), arp_vol, 'pluck'))
            # мелодия
            lead_r = lead_rhythms.get(mood, lead_rhythms['calm'])
            skip_bar = (mood in ('calm', 'dark', 'mystic') and bar % 4 == 3)
            if not skip_bar:
                for off_b, dur_b in lead_r:
                    # шаг по ладу с возвратом к тонам аккорда на сильных долях
                    if off_b == 0.0:
                        lead_deg = rng.choice([deg % slen, (deg + 2) % slen, (deg + 4) % slen])
                    else:
                        lead_deg = (lead_deg + rng.choice([-1, 1, 1, 2])) % slen
                    octv = 12 if mood != 'dark' else 0
                    timbre = 'bell' if mood == 'mystic' else 'pluck'
                    events.append(('note', tcur + off_b * beat, dur_b * beat * 0.92,
                                   hz(root + scale[lead_deg] + octv), lead_vol, timbre))

        return duration, events

    def _render_events(self, duration, events, bg=False):
        """Синтез событий в mono-буфер int16. numpy — векторами (быстро),
        без numpy — питоновские циклы (фолбэк)."""
        rate = mixer_rate()
        if _np is not None:
            try:
                return self._render_events_np(duration, events, rate, bg)
            except Exception:
                pass
        return self._render_events_py(duration, events, rate, bg)

    def _render_events_np(self, duration, events, rate, bg=False):
        """Векторизованный синтез: сотни sin-циклов на ноту -> пару numpy-вызовов."""
        np = _np
        n = int(rate * duration)
        mix = np.zeros(n, dtype=np.float64)
        TAU = 2.0 * math.pi
        for idx, ev in enumerate(events):
            kind = ev[0]
            if kind == 'note':
                t0, dur, f0, vol, timbre = ev[1], ev[2], ev[3], ev[4], ev[5]
                i0 = max(0, int(t0 * rate)); i1 = min(n, int((t0 + dur) * rate))
                seg = i1 - i0
                if seg < 32:
                    continue
                if timbre == 'pluck':
                    att = max(8, int(0.006 * rate)); rel = max(8, int(0.10 * rate))
                elif timbre == 'bass':
                    att = max(8, int(0.02 * rate)); rel = max(8, int(0.20 * rate))
                elif timbre == 'bell':
                    att = max(8, int(0.004 * rate)); rel = max(8, int(0.25 * rate))
                else:
                    att = max(8, int(0.30 * rate)); rel = max(8, int(0.30 * rate))
                tau = max(1.0, 0.16 * rate)
                k = np.arange(seg, dtype=np.float64)
                env = np.ones(seg)
                a = min(att, seg); r = min(rel, seg)
                if a > 0: env[:a] = np.linspace(0.0, 1.0, a, endpoint=False)
                if 0 < r < seg: env[seg - r:] = np.linspace(1.0, 0.0, r, endpoint=False)
                ph = k * (TAU * f0 / rate)
                if timbre == 'pad':
                    s = (np.sin(ph) * 0.62 + np.sin(ph * 2.0) * 0.16
                         + np.sin(ph * 2.004 + 1.3) * 0.30 + np.sin(ph * 3.0) * 0.06)
                elif timbre == 'bass':
                    s = np.sin(ph) * 0.82 + np.sin(ph * 2.0) * 0.22
                elif timbre == 'pluck':
                    env *= np.exp(-k / tau)
                    s = np.sin(ph) * 0.72 + np.sin(ph * 2.0) * 0.18 * np.exp(-k / (tau * 0.5))
                else:  # bell
                    env *= np.exp(-k / (tau * 0.8))
                    s = np.sin(ph) * 0.55 + np.sin(ph * 2.76) * 0.22 + np.sin(ph * 5.4) * 0.08
                mix[i0:i1] += s * vol * env
            elif kind == 'noise':
                t0, dur, vol, tone = ev[1], ev[2], ev[3], ev[4]
                i0 = max(0, int(t0 * rate)); i1 = min(n, int((t0 + dur) * rate))
                seg = i1 - i0
                if seg < 8:
                    continue
                kk = np.arange(seg, dtype=np.float64)
                env = (1.0 - kk / seg) ** 2
                v = np.random.default_rng(idx).uniform(-1.0, 1.0, seg) \
                    + tone * np.sin(TAU * tone * kk / rate)
                mix[i0:i1] += v * vol * env
            else:  # kick
                t0, vol = ev[1], ev[2]
                i0 = max(0, int(t0 * rate))
                seg = int(0.14 * rate)
                if seg < 4 or i0 >= n:
                    continue
                kk = np.arange(seg, dtype=np.float64)
                fr = 110.0 + (42.0 - 110.0) * (kk / seg)
                ph = np.cumsum(TAU * fr / rate)
                env = np.exp(-kk / (0.035 * rate))
                iend = min(n, i0 + seg)
                mix[i0:iend] += np.sin(ph[:iend - i0]) * vol * env[:iend - i0]
            if bg and idx % 4 == 3:
                time.sleep(0.006)  # отдать кадры основному потоку
        peak = float(np.max(np.abs(mix))) if n else 1e-6
        gain = min(1.5, 0.78 / max(peak, 1e-6))
        buf16 = (np.clip(mix * gain, -1.0, 1.0) * 26000).astype(np.int16)
        return array.array('h', buf16.tobytes())

    def _render_events_py(self, duration, events, rate, bg=False):
        """Синтез событий в mono-буфер int16. bg=True — микропаузы между нотами,
        чтобы фоновый поток не отнимал кадры у игры (первый запуск без лагов)."""
        n = int(rate * duration)
        mix = [0.0] * n
        sin = math.sin; exp = math.exp; TAU = 2.0 * math.pi

        def add_note(t0, dur, f0, vol, timbre='pad'):
            i0 = max(0, int(t0 * rate))
            i1 = min(n, int((t0 + dur) * rate))
            seg = i1 - i0
            if seg < 32:
                return
            if timbre == 'pluck':
                att = max(8, int(0.006 * rate)); rel = max(8, int(0.10 * rate))
            elif timbre == 'bass':
                att = max(8, int(0.02 * rate)); rel = max(8, int(0.20 * rate))
            elif timbre == 'bell':
                att = max(8, int(0.004 * rate)); rel = max(8, int(0.25 * rate))
            else:
                att = max(8, int(0.30 * rate)); rel = max(8, int(0.30 * rate))
            tau = max(1.0, 0.16 * rate)
            step = TAU * f0 / rate
            for k in range(seg):
                if k < att:
                    env = k / att
                elif k > seg - rel:
                    env = (seg - k) / rel
                else:
                    env = 1.0
                ph = k * step
                if timbre == 'pad':
                    s = (sin(ph) * 0.62 + sin(ph * 2.0) * 0.16
                         + sin(ph * 2.004 + 1.3) * 0.30 + sin(ph * 3.0) * 0.06)
                elif timbre == 'bass':
                    s = sin(ph) * 0.82 + sin(ph * 2.0) * 0.22
                elif timbre == 'pluck':
                    env *= exp(-k / tau)
                    s = sin(ph) * 0.72 + sin(ph * 2.0) * 0.18 * exp(-k / (tau * 0.5))
                else:  # bell
                    env *= exp(-k / (tau * 0.8))
                    s = sin(ph) * 0.55 + sin(ph * 2.76) * 0.22 + sin(ph * 5.4) * 0.08
                mix[i0 + k] += s * vol * env

        def add_noise(t0, dur, vol, tone=0.0):
            i0 = max(0, int(t0 * rate)); i1 = min(n, int((t0 + dur) * rate))
            seg = i1 - i0
            if seg < 8:
                return
            for k in range(seg):
                env = (1.0 - k / seg) ** 2
                v = (random.random() * 2.0 - 1.0) + tone * sin(TAU * tone * k / rate)
                mix[i0 + k] += v * vol * env

        def add_kick(t0, vol=0.5):
            i0 = max(0, int(t0 * rate))
            seg = int(0.14 * rate)
            f0, f1 = 110.0, 42.0
            ph = 0.0
            for k in range(seg):
                fr = f0 + (f1 - f0) * (k / seg)
                ph += TAU * fr / rate
                env = exp(-k / (0.035 * rate))
                if i0 + k < n:
                    mix[i0 + k] += sin(ph) * vol * env

        for idx, ev in enumerate(events):
            if ev[0] == 'note':
                add_note(ev[1], ev[2], ev[3], ev[4], ev[5])
            elif ev[0] == 'noise':
                add_noise(ev[1], ev[2], ev[3], ev[4])
            else:
                add_kick(ev[1], ev[2])
            if bg and idx % 4 == 3:
                time.sleep(0.006)  # отдать кадры основному потоку

        # нормализация + в int16
        peak = 1e-6
        for v in mix:
            av = v if v >= 0 else -v
            if av > peak: peak = av
        gain = min(1.5, 0.78 / peak)
        buf = array.array('h')
        amp = 26000
        for i in range(n):
            v = mix[i] * gain
            if v > 1.0: v = 1.0
            elif v < -1.0: v = -1.0
            buf.append(int(amp * v))
        return buf

    def _compose_fast(self, root, mode='major', bpm=72, mood='calm'):
        duration, events = self._plan_track(root, mode, bpm, mood)
        return make_sound(self._render_events(duration, events))

    def set_volume(self, master_vol):
        self.vol = max(0.0, min(0.35, master_vol * 0.45))
        if self.xfade is None:
            ch = self.ch_a if self.active == 'a' else self.ch_b
            if ch and ch.get_busy():
                ch.set_volume(self.vol)

    def _main_ch(self):
        return self.ch_a if self.active == 'a' else self.ch_b

    def _other_ch(self):
        return self.ch_b if self.active == 'a' else self.ch_a

    def _ease(self, x):
        x = max(0.0, min(1.0, x))
        return x * x * (3 - 2 * x)

    def _tick_xfade(self):
        if not self.xfade:
            return
        t = (time.time() - self.xfade['t0']) / self.xfade['dur']
        if t >= 1.0:
            try: self.xfade['from'].stop()
            except Exception: pass
            try: self.xfade['to'].set_volume(self.vol)
            except Exception: pass
            self.active = self.xfade['to_name']
            self.xfade = None
            return
        e = self._ease(t)
        try:
            self.xfade['from'].set_volume(self.vol * (1.0 - e))
            self.xfade['to'].set_volume(self.vol * e)
        except Exception:
            pass

    def _start_xfade(self, key):
        other = self._other_ch()
        main = self._main_ch()
        snd = self._ensure(key)
        self._played_snd = snd
        try:
            other.stop()
            other.set_volume(0.0)
            other.play(snd, loops=-1)
            to_name = 'b' if self.active == 'a' else 'a'
            self.xfade = {
                'from': main, 'to': other, 'to_name': to_name,
                't0': time.time(), 'dur': max(0.5, float(self.FADE_SEC)),
            }
            self.current = key
        except Exception:
            try:
                main.play(snd, loops=-1, fade_ms=int(self.FADE_SEC * 1000))
                main.set_volume(self.vol)
                self.current = key
            except Exception:
                pass

    def update(self, biome_key, is_night=False):
        if not self.enabled or not self.ch_a:
            return
        self._tick_xfade()
        key = biome_key
        if is_night and key in ('forest', 'snow', 'jungle', 'desert'):
            key = 'night'
        if key not in self.specs:
            key = 'forest'
        if self.xfade is not None:
            return
        if key == self.current and self._main_ch().get_busy():
            # полный трек догенерировался в фоне? — незаметно подменяем
            new_snd = self.loops.get(key)
            if (new_snd is not None and new_snd is not self._played_snd
                    and key not in self._generating):
                self._start_xfade(key)
            self.pending = None
            return
        now = time.time()
        if key != self.pending:
            self.pending = key
            self.pending_since = now
            return
        if now - self.pending_since < self.HOLD_SEC:
            return
        if self.current is None or not self._main_ch().get_busy():
            try:
                ch = self._main_ch()
                snd = self._ensure(key)
                self._played_snd = snd
                ch.set_volume(0.0)
                ch.play(snd, loops=-1)
                self.xfade = {
                    'from': self._other_ch(), 'to': ch, 'to_name': self.active,
                    't0': time.time(), 'dur': max(0.6, self.FADE_SEC * 0.5),
                }
                try: self._other_ch().stop()
                except Exception: pass
                self.current = key
                self.pending = None
            except Exception:
                pass
            return
        self._start_xfade(key)
        self.pending = None

    def stop(self):
        self.xfade = None
        self.pending = None
        for ch in (self.ch_a, self.ch_b):
            if ch:
                try: ch.fadeout(400)
                except Exception: pass
        self.current = None

music = BiomeMusic()
try: music.preload(first_key='menu')  # первой генерируем тему меню (она звучит при запуске)
except Exception: pass

# ==================== ГЕНЕРАЦИЯ ====================
def make_noise(w, h, scale, seed):
    rnd = random.Random(seed); gw, gh = w//scale + 2, h//scale + 2
    grid = [[rnd.random() for _ in range(gh)] for _ in range(gw)]
    out = [[0.0]*h for _ in range(w)]
    for x in range(w):
        for y in range(h):
            gx, gy = x/scale, y/scale; x0, y0 = int(gx), int(gy)
            fx, fy = gx-x0, gy-y0; fx = fx*fx*(3-2*fx); fy = fy*fy*(3-2*fy)
            v00 = grid[x0][y0]; v10 = grid[x0+1][y0]; v01 = grid[x0][y0+1]; v11 = grid[x0+1][y0+1]
            a = v00 + (v10-v00)*fx; b = v01 + (v11-v01)*fx
            out[x][y] = a + (b-a)*fy
    return out

def place_ore_vein(w, x, y, block_id, size, ore_set):
    """Жила руды как в майнкрафте/терке: случайное блуждание от затравки,
    непрерывная цепочка блоков (только по камню), редкие ответвления."""
    if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): return
    if w[x][y] not in ore_set: return
    cx3, cy3 = x, y
    placed = 0
    tries = 0
    while placed < size and tries < size * 4:
        tries += 1
        if w[cx3][cy3] in ore_set:
            w[cx3][cy3] = block_id
            placed += 1
        dx3, dy3 = random.choice(((1,0),(-1,0),(0,1),(0,-1),(1,1),(-1,-1),(1,-1),(-1,1)))
        nx3, ny3 = cx3 + dx3, cy3 + dy3
        if 0 <= nx3 < WORLD_W and 0 <= ny3 < WORLD_H:
            cx3, cy3 = nx3, ny3
        # редкое ответвление: маленький хвост вбок
        if placed > 1 and random.random() < 0.12:
            bx3 = cx3 + random.randint(-1, 1); by3 = cy3 + random.randint(-1, 1)
            if 0 <= bx3 < WORLD_W and 0 <= by3 < WORLD_H and w[bx3][by3] in ore_set:
                w[bx3][by3] = block_id

def plant_tree(w, x, gy):
    th = random.randint(4, 7)
    for i in range(1, th+1):
        if gy - i >= 0: w[x][gy-i] = WOOD
    top = gy - th
    for dx in range(-2, 3):
        for dy in range(-2, 2):
            lx, ly = x+dx, top+dy
            if 0 <= lx < WORLD_W and 0 <= ly < WORLD_H and w[lx][ly] == AIR and abs(dx)+abs(dy) < 4:
                w[lx][ly] = LEAVES

def plant_palm(w, x, gy):
    """Пальма: высокий тонкий ствол и крестовая крона."""
    th = random.randint(6, 9)
    for i in range(1, th + 1):
        if gy - i >= 0: w[x][gy - i] = WOOD
    top = gy - th
    for dx, dy in ((-2, 0), (-1, -1), (0, -1), (1, -1), (2, 0), (0, 1), (-3, 1), (3, 1)):
        lx, ly = x + dx, top + dy
        if 0 <= lx < WORLD_W and 0 <= ly < WORLD_H and w[lx][ly] == AIR:
            w[lx][ly] = LEAVES

def plant_spruce(w, x, gy):
    """Снежная ель: треугольная крона ярусами."""
    th = random.randint(8, 12)
    for i in range(1, th + 1):
        if gy - i >= 0: w[x][gy - i] = WOOD
    wid = 1
    for lvl in range(th):
        y = gy - th + lvl
        if lvl > 0 and lvl % 2 == 0: wid = min(7, wid + 2)
        for dx in range(-(wid // 2), wid // 2 + 1):
            lx = x + dx
            if 0 <= lx < WORLD_W and 0 <= y < WORLD_H and w[lx][y] == AIR:
                w[lx][y] = LEAVES

def plant_giant(w, x, gy):
    """Гигантское дерево: толстый ствол и широкая крона."""
    tw = random.choice((2, 3))
    th = random.randint(10, 14)
    for i in range(1, th + 1):
        for dx in range(tw):
            gx = x + dx
            if 0 <= gx < WORLD_W and gy - i >= 0: w[gx][gy - i] = WOOD
    top = gy - th
    cw = 5 + tw * 2
    for dx in range(-cw // 2, cw // 2 + 1):
        for dy in range(-2, 2):
            lx, ly = x + tw // 2 + dx, top + dy
            if 0 <= lx < WORLD_W and 0 <= ly < WORLD_H and w[lx][ly] == AIR and abs(dx) + abs(dy) < cw // 2 + 1:
                w[lx][ly] = LEAVES

def place_cactus(w, x, gy):
    """Кактус 1-3 в высоту, иногда с ветвями."""
    ch = random.randint(1, 3)
    for i in range(1, ch + 1):
        if gy - i >= 0: w[x][gy - i] = CACTUS
    if ch >= 2 and random.random() < 0.7:
        arm_y = gy - ch + random.randint(0, 1)
        ax = x + random.choice((-1, 1))
        if 0 <= ax < WORLD_W and 0 <= arm_y < WORLD_H and w[ax][arm_y] == AIR:
            w[ax][arm_y] = CACTUS
            if random.random() < 0.5 and 0 <= arm_y - 1 < WORLD_H and w[ax][arm_y - 1] == AIR:
                w[ax][arm_y - 1] = CACTUS

def generate_world(hardmode=False):
    seed = random.randint(0, 999999)
    STRUCTURE_CHESTS.clear()
    gen_chests = {}  # сундуки, поставленные структурами (заполняется по ходу генерации)
    w = [[AIR]*WORLD_H for _ in range(WORLD_W)]
    sy = []
    base = WORLD_H // 3 + 40  # больше неба над поверхностью — под летающие острова
    for x in range(WORLD_W):
        h = base + int(8*math.sin(x*0.08) + 5*math.sin(x*0.023) + 3*math.sin(x*0.21))
        sy.append(h)
        for y in range(h, WORLD_H):
            if y == h: w[x][y] = GRASS
            elif y < h+4: w[x][y] = DIRT
            else: w[x][y] = STONE
    biome = []; x = 0
    # колода биомов: все 6 биомов гарантированно попадают в каждый мир
    # (лес первым — у левого края), дальше добор случайными
    mandatory = ['forest', 'desert', 'snow', 'jungle', 'crimson', 'swamp']
    random.shuffle(mandatory)
    mandatory.remove('forest'); mandatory.insert(0, 'forest')
    deck = mandatory + [random.choice(['forest', 'desert', 'snow', 'jungle', 'crimson', 'swamp'])
                        for _ in range(4)]
    di = 0
    while x < WORLD_W:
        k = deck[di % len(deck)]; di += 1
        # крупные биомы (как в Террарии), обязательные чуть короче — чтобы все шесть влезли
        L = random.randint(60, min(130, max(60, WORLD_W // 6))) if di <= len(mandatory) \
            else random.randint(60, 110)
        for _ in range(L):
            if x >= WORLD_W: break
            biome.append(k); x += 1
    biome = biome[:WORLD_W]
    # океаны по обоим краям мира (как в Террарии)
    edge = max(16, WORLD_W // 40)
    for x in list(range(edge)) + list(range(WORLD_W - edge, WORLD_W)):
        biome[x] = 'ocean'
    for x in range(WORLD_W):
        h = sy[x]
        if biome[x] == 'desert':
            for y in range(h, min(h+6, WORLD_H)): w[x][y] = SAND
        elif biome[x] == 'snow': w[x][h] = SNOW
        elif biome[x] == 'jungle':
            for y in range(h, min(h+4, WORLD_H)): w[x][y] = JUNGLE_GRASS
        elif biome[x] == 'crimson':
            for y in range(h, min(h+4, WORLD_H)): w[x][y] = CRIMSON_STONE
        elif biome[x] == 'swamp':
            for y in range(h, min(h+3, WORLD_H)): w[x][y] = DIRT
            w[x][h] = GRASS
        elif biome[x] == 'ocean':
            for y in range(h, min(h+3, WORLD_H)): w[x][y] = SAND
    # болото: мелкие водоёмы в понижениях
    x = 0
    while x < WORLD_W:
        if biome[x] == 'swamp' and 6 < x < WORLD_W - 8 and random.random() < 0.16:
            pw = random.randint(2, 6)
            depth = random.randint(1, 2)
            for dx5 in range(pw):
                xx = x + dx5
                if xx >= WORLD_W: break
                h5 = sy[xx]
                for dy5 in range(depth):
                    yy = h5 + dy5
                    if yy < WORLD_H and w[xx][yy] in (GRASS, DIRT):
                        w[xx][yy] = WATER
            x += pw
        x += 1
    n1 = make_noise(WORLD_W, WORLD_H, 8, seed); n2 = make_noise(WORLD_W, WORLD_H, 4, seed+1)
    for x in range(WORLD_W):
        for y in range(WORLD_H):
            d = y - sy[x]
            if d < 4: continue
            if n1[x][y]*0.6 + n2[x][y]*0.4 > 0.66 - min(0.12, d*0.003):
                w[x][y] = AIR
    stone_set = {STONE}
    for x in range(WORLD_W):
        for y in range(sy[x]+5, WORLD_H):
            if w[x][y] == STONE:
                d = y - sy[x]
                # редкие затравки жил (как в майне/терке), плотность ~10% камня
                if random.random() < 0.0045: place_ore_vein(w, x, y, COPPER_ORE, random.randint(4, 8), stone_set)
                elif random.random() < 0.005: place_ore_vein(w, x, y, COAL, random.randint(4, 8), stone_set)
                elif d > 10 and random.random() < 0.0045: place_ore_vein(w, x, y, IRON_ORE, random.randint(5, 9), stone_set)
                elif d > 25 and random.random() < 0.003: place_ore_vein(w, x, y, GOLD_ORE, random.randint(3, 6), stone_set)
                elif d > 40 and random.random() < 0.0018: place_ore_vein(w, x, y, RUBY_ORE, random.randint(2, 5), stone_set)
                elif d > 60 and random.random() < 0.0014: place_ore_vein(w, x, y, DIAMOND_ORE, random.randint(2, 4), stone_set)
                elif d > 80 and random.random() < 0.0012: place_ore_vein(w, x, y, OBSIDIAN, random.randint(2, 5), stone_set)
                elif d > 100 and random.random() < 0.0009: place_ore_vein(w, x, y, CRYSTAL_ORE, random.randint(2, 3), stone_set)
    if hardmode:
        for x in range(WORLD_W):
            for y in range(sy[x]+30, WORLD_H):
                if w[x][y] == STONE and random.random() < 0.006:
                    place_ore_vein(w, x, y, COBALT_ORE, random.randint(3, 6), stone_set)
                elif w[x][y] == STONE and random.random() < 0.004:
                    place_ore_vein(w, x, y, MYTHRIL_ORE, random.randint(2, 5), stone_set)
                elif w[x][y] == STONE and random.random() < 0.003:
                    place_ore_vein(w, x, y, ADAMANTITE_ORE, random.randint(2, 4), stone_set)
    for x in range(WORLD_W):
        for y in range(WORLD_H-20, WORLD_H):
            if w[x][y] == STONE: w[x][y] = HELL_STONE
            elif w[x][y] == AIR and random.random() < 0.4: w[x][y] = LAVA
    for x in range(WORLD_W):
        for y in range(sy[x]+6, WORLD_H-1):
            if w[x][y] == AIR and BLOCKS[w[x][y+1]]['solid'] and random.random() < 0.02:
                w[x][y] = MUSHROOM
    last = -10
    for x in range(5, WORLD_W-5):
        if x - last < 3: continue
        gy = sy[x]
        if biome[x] == 'swamp':
            # на болоте редкие корявые деревья + грибы у воды
            if w[x][gy] == GRASS and random.random() < 0.05:
                plant_tree(w, x, gy); last = x
            elif w[x][gy] == GRASS and random.random() < 0.08:
                w[x][gy + 1] = MUSHROOM if gy + 1 < WORLD_H else w[x][gy + 1]
        elif biome[x] == 'desert' and w[x][gy] == SAND:
            r2 = random.random()
            if r2 < 0.10: place_cactus(w, x, gy); last = x
        elif biome[x] == 'jungle' and w[x][gy] == JUNGLE_GRASS:
            r2 = random.random()
            if r2 < 0.05: plant_giant(w, x, gy); last = x      # гиганты джунглей
            elif r2 < 0.40: plant_tree(w, x, gy); last = x     # плотный лес
            elif r2 < 0.45 and gy + 1 < WORLD_H: w[x][gy + 1] = MUSHROOM
        elif biome[x] == 'forest' and w[x][gy] == GRASS:
            r2 = random.random()
            if r2 < 0.02: plant_giant(w, x, gy); last = x      # редкие гиганты леса
            elif r2 < 0.17: plant_tree(w, x, gy); last = x
        elif biome[x] == 'snow' and w[x][gy] == SNOW:
            r2 = random.random()
            if r2 < 0.10: plant_spruce(w, x, gy); last = x     # ели ярусами
            elif r2 < 0.20: plant_tree(w, x, gy); last = x
    # лианы в джунглях: свисают с листвы вниз
    for x in range(2, WORLD_W-2):
        if biome[x] != 'jungle': continue
        for y in range(max(1, sy[x]-24), sy[x]):
            if w[x][y] == LEAVES and w[x][y+1] == AIR and random.random() < 0.10:
                for k in range(1, random.randint(2, 5)):
                    if y+k < WORLD_H and w[x][y+k] == AIR: w[x][y+k] = VINE
                    else: break
    # багряные сердца на поверхности багрянца (разбиваются киркой — полезный лут)
    for x in range(4, WORLD_W-4):
        if biome[x] == 'crimson' and w[x][sy[x]] == CRIMSON_STONE and w[x][sy[x]-1] == AIR and random.random() < 0.025:
            w[x][sy[x]-1] = CRIMSON_HEART
    # 5 озёр; в снежном биоме они замерзают (скользкий лёд!)
    for _ in range(5):
        cx2 = random.randint(20, WORLD_W-20)
        fill_b = ICE if biome[cx2] == 'snow' else WATER
        for x in range(cx2-4, cx2+5):
            if 0 <= x < WORLD_W:
                h = sy[x]; w[x][h] = fill_b
                if h+1 < WORLD_H: w[x][h+1] = fill_b
    # океаны: мелкое море в центре сегмента, сухой песчаный пляж и пальмы по краям
    st0 = None
    for x in range(WORLD_W + 1):
        o = x < WORLD_W and biome[x] == 'ocean'
        if o and st0 is None: st0 = x
        elif not o and st0 is not None:
            s1 = x - 1
            seg_len = s1 - st0 + 1
            w0 = max(2, int(seg_len * 0.3))
            for x2 in range(st0, s1 + 1):
                for y2 in range(sy[x2], min(sy[x2] + 3, WORLD_H)):
                    w[x2][y2] = SAND
            for x2 in range(st0 + w0, s1 - w0 + 1):
                if sy[x2] - 2 >= 0 and w[x2][sy[x2] - 1] == AIR:
                    w[x2][sy[x2] - 2] = WATER; w[x2][sy[x2] - 1] = WATER
            for x2 in (st0 + 1, st0 + 2, s1 - 2, s1 - 1):
                if 0 <= x2 < WORLD_W and w[x2][sy[x2]] == SAND and w[x2][sy[x2] - 1] == AIR and random.random() < 0.6:
                    plant_palm(w, x2, sy[x2])
            st0 = None
    # ==================== ПОДВОДНЫЕ РУИНЫ в океанах (round12) ====================
    st0 = None
    for x in range(WORLD_W + 1):
        o = x < WORLD_W and biome[x] == 'ocean'
        if o and st0 is None: st0 = x
        elif not o and st0 is not None:
            s1 = x - 1
            if s1 - st0 >= 14 and random.random() < 0.8:
                rx0 = random.randint(st0 + 3, max(st0 + 4, s1 - 12))
                rw3, rh3 = random.randint(6, 9), 6
                if rx0 + rw3 + 1 < WORLD_W and sy[rx0] + rh3 + 2 < WORLD_H - 22:
                    # затопленный бассейн: углубляем дно, пол руин — песчаник
                    for x2 in range(rx0, rx0 + rw3):
                        for y2 in range(sy[x2], sy[x2] + rh3):
                            if y2 < WORLD_H: w[x2][y2] = WATER
                        w[x2][sy[x2] + rh3] = SANDSTONE
                    # стены руин из песчаника, торчащие из воды, с брешами
                    floor_y = sy[rx0] + rh3
                    top_y = sy[rx0] - random.randint(2, 4)
                    for wallx in (rx0, rx0 + rw3 - 1):
                        for y2 in range(top_y, floor_y):
                            if random.random() < 0.15: continue  # руины разрушены
                            if 0 <= y2 < WORLD_H: w[wallx][y2] = SANDSTONE
                    # полустена-колонна внутри + сундук на дне
                    colx = rx0 + rw3 // 2
                    for y2 in range(floor_y - 3, floor_y):
                        if random.random() < 0.8 and 0 <= y2 < WORLD_H: w[colx][y2] = SANDSTONE
                    chx = rx0 + 2; chy = floor_y - 1
                    if w[chx][chy] == WATER:
                        w[chx][chy] = CHEST
                        gen_chests[(chx, chy)] = generate_ruin_loot()
                        STRUCTURE_CHESTS.add((chx, chy))
                    chx2 = rx0 + rw3 - 3
                    if w[chx2][chy] == WATER:
                        w[chx2][chy] = CHEST
                        gen_chests[(chx2, chy)] = generate_ruin_loot()
                        STRUCTURE_CHESTS.add((chx2, chy))
            st0 = None
    # ==================== ЗАДНИЙ ФОН (стены) ====================
    walls = [[WALL_NONE]*WORLD_H for _ in range(WORLD_W)]
    hell_top = WORLD_H - 20
    for x in range(WORLD_W):
        s = sy[x]
        for y in range(WORLD_H):
            if y > s:
                if y >= hell_top: walls[x][y] = WALL_HELL
                elif y < s + 6: walls[x][y] = WALL_DIRT
                else: walls[x][y] = WALL_STONE
    # ==================== ПОДЗЕМЕЛЬЯ ====================
    # чем больше мир — тем больше данжей (small 2, medium 3, large 4, huge 6)
    n_dungeons = 2 + max(0, (WORLD_W - 400) // 300)
    for _ in range(n_dungeons):
        for _try in range(30):
            dx0 = random.randint(15, WORLD_W-25)
            dy0 = random.randint(int(WORLD_H*0.55), int(WORLD_H*0.78))
            rw, rh = random.randint(10, 15), random.randint(6, 9)
            if dy0 + rh + 3 >= hell_top - 2: continue  # не лезем в лаву
            for x in range(dx0, dx0+rw):
                for y in range(dy0, dy0+rh):
                    if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): continue
                    walls[x][y] = WALL_DUNGEON
                    edge = (x in (dx0, dx0+rw-1)) or (y in (dy0, dy0+rh-1))
                    if edge: w[x][y] = DUNGEON_BRICK
                    else: w[x][y] = AIR
            for _t in range(3):
                tx2 = random.randint(dx0+2, dx0+rw-3); ty2 = random.randint(dy0+1, dy0+rh-2)
                if w[tx2][ty2] == AIR: w[tx2][ty2] = TORCH
            chx = random.randint(dx0+2, dx0+rw-3)
            chy = dy0 + rh - 2
            if 0 <= chx < WORLD_W and 0 <= chy < WORLD_H and w[chx][chy] == AIR:
                w[chx][chy] = CHEST
                gen_chests[(chx, chy)] = generate_dungeon_loot()
            break
    # ==================== РУИНЫ на поверхности ====================
    for _ in range(3):
        rx0 = random.randint(10, WORLD_W-12)
        base = sy[rx0]
        rw2 = random.randint(4, 7)
        rh2 = random.randint(3, 6)
        for i in range(rw2):
            x = rx0 + i
            if x >= WORLD_W: break
            col_h = rh2 - random.randint(0, 2)
            for j in range(col_h):
                y = base - 1 - j
                if y < 1: break
                if random.random() < 0.25: continue  # брешь в руинах
                w[x][y] = BRICK
        if random.random() < 0.6:
            cx3 = min(WORLD_W-2, rx0 + rw2 // 2)
            for cy3 in range(base-1, max(1, base-rh2-1), -1):
                if cy3 + 1 >= WORLD_H: continue
                if w[cx3][cy3] == AIR and BLOCKS[w[cx3][cy3+1]]['solid']:
                    w[cx3][cy3] = CHEST
                    gen_chests[(cx3, cy3)] = generate_chest_loot()
                    break
    # ==================== ПИРАМИДЫ в пустынях (как в Террарии) ====================
    st0 = None
    for x in range(WORLD_W + 1):
        o = x < WORLD_W and biome[x] == 'desert'
        if o and st0 is None: st0 = x
        elif not o and st0 is not None:
            s1 = x - 1
            if random.random() < 0.7:
                cxp = (st0 + s1) // 2
                half = 5
                gy = sy[cxp]
                for lvl in range(half + 1):
                    y = gy - 1 - lvl
                    for dx in range(half - lvl, half + lvl + 1):
                        x2 = cxp + dx
                        if 0 <= x2 < WORLD_W and 0 <= y < WORLD_H and w[x2][y] == AIR:
                            w[x2][y] = SANDSTONE
                # вход-вершина и вертикальная шахта вниз к сокровищнице
                for x2 in range(cxp - 1, cxp + 2):
                    for y2 in range(gy - 2, gy):
                        if 0 <= x2 < WORLD_W and 0 <= y2 < WORLD_H: w[x2][y2] = AIR
                ry0 = min(gy + random.randint(6, 9), hell_top - 8)
                for y2 in range(gy, ry0):
                    if y2 < WORLD_H: w[cxp][y2] = AIR
                # подземная комната сокровищ: песчаниковый саркофаг, шипы по углам
                rw4, rh4 = 7, 5
                lx0 = cxp - rw4 // 2
                if ry0 + rh4 + 2 < hell_top and lx0 > 0 and lx0 + rw4 < WORLD_W:
                    for x2 in range(lx0, lx0 + rw4):
                        for y2 in range(ry0, ry0 + rh4):
                            edge = (x2 in (lx0, lx0 + rw4 - 1)) or (y2 in (ry0, ry0 + rh4 - 1))
                            walls[x2][y2] = WALL_STONE
                            w[x2][y2] = SANDSTONE if edge else AIR
                    for spx in (lx0 + 1, lx0 + rw4 - 2):
                        w[spx][ry0 + rh4 - 2] = SPIKE
                    chx, chy = cxp, ry0 + rh4 - 2
                    if w[chx][chy] == AIR:
                        w[chx][chy] = CHEST
                        gen_chests[(chx, chy)] = generate_pyramid_loot()
                        STRUCTURE_CHESTS.add((chx, chy))
                # у вершины обычный сундук-приманка
                chx, chy = cxp, gy - 1
                if 0 <= chx < WORLD_W and 0 <= chy < WORLD_H and w[chx][chy] == AIR and BLOCKS[w[chx][chy + 1]]['solid']:
                    w[chx][chy] = CHEST
                    gen_chests[(chx, chy)] = generate_chest_loot()
            st0 = None
    # ==================== ХРАМ ДЖУНГЛЕЙ (под землёй, round12) ====================
    st0 = None
    for x in range(WORLD_W + 1):
        o = x < WORLD_W and biome[x] == 'jungle'
        if o and st0 is None: st0 = x
        elif not o and st0 is not None:
            s1 = x - 1
            if s1 - st0 >= 30 and random.random() < 0.8:
                tx0 = random.randint(st0 + 8, s1 - 9)
                ty0 = min(sy[tx0] + random.randint(40, 55), hell_top - 16)
                tw, th = 13, 9
                for x2 in range(tx0, tx0 + tw):
                    for y2 in range(ty0, ty0 + th):
                        if not (0 <= x2 < WORLD_W and 0 <= y2 < WORLD_H): continue
                        edge = (x2 in (tx0, tx0 + tw - 1)) or (y2 in (ty0, ty0 + th - 1))
                        walls[x2][y2] = WALL_STONE
                        w[x2][y2] = JUNGLE_BRICK if edge else AIR
                # внутренняя перегородка с проходом в сокровищницу
                mid = tx0 + tw // 2
                for y2 in range(ty0 + 1, ty0 + th - 1):
                    w[mid][y2] = JUNGLE_BRICK
                gap = ty0 + th // 2
                w[mid][gap] = AIR
                if gap + 1 < ty0 + th - 1: w[mid][gap + 1] = AIR
                # шипы в первой комнате и факелы
                for spx in (tx0 + 2, tx0 + 4):
                    w[spx][ty0 + th - 2] = SPIKE
                for tpx, tpy in ((tx0 + 1, ty0 + 1), (tx0 + tw - 2, ty0 + th - 2)):
                    if w[tpx][tpy] == AIR: w[tpx][tpy] = TORCH
                # сундук храма в дальней комнате
                chx, chy = tx0 + tw - 3, ty0 + th - 2
                if 0 <= chx < WORLD_W and w[chx][chy] == AIR:
                    w[chx][chy] = CHEST
                    gen_chests[(chx, chy)] = generate_jungle_loot()
                    STRUCTURE_CHESTS.add((chx, chy))
            st0 = None
    # ==================== ЗАМЁРЗШИЕ СУНДУКИ в снежных пещерах (round12) ====================
    n_frozen = 3 + WORLD_W // 900
    placed_f = 0
    for _try in range(80):
        if placed_f >= n_frozen: break
        fx0 = random.randint(20, WORLD_W - 12)
        if biome[fx0] != 'snow': continue
        fy0 = sy[fx0] + random.randint(12, 38)
        fw, fh = 7, 5
        if fy0 + fh + 3 >= hell_top or fx0 + fw >= WORLD_W: continue
        ok = all(w[fx0 + dx][fy0 + dy] in (STONE, DIRT, ICE, SNOW, AIR, GRASS)
                 for dx in range(-1, fw + 1) for dy in range(-1, fh + 1))
        if not ok: continue
        for x2 in range(fx0, fx0 + fw):
            for y2 in range(fy0, fy0 + fh):
                edge = (x2 in (fx0, fx0 + fw - 1)) or (y2 in (fy0, fy0 + fh - 1))
                walls[x2][y2] = WALL_STONE
                w[x2][y2] = ICE if edge else AIR
        w[fx0 + 1][fy0 + fh - 2] = SPIKE
        if w[fx0 + fw - 2][fy0 + 1] == AIR: w[fx0 + fw - 2][fy0 + 1] = TORCH
        chx, chy = fx0 + fw - 2, fy0 + fh - 2
        w[chx][chy] = CHEST
        gen_chests[(chx, chy)] = generate_frozen_loot()
        STRUCTURE_CHESTS.add((chx, chy))
        placed_f += 1
    # ==================== ЛЕТАЮЩИЕ ОСТРОВА ====================
    n_isl = 2 + WORLD_W // 700
    isl_spots = []
    for _ in range(n_isl):
        for _try in range(50):
            ix = random.randint(25, WORLD_W - 26)
            iy = random.randint(max(18, sy[ix] - 120), sy[ix] - 55)
            if iy < 4: continue
            if all(abs(ix - ox) > 55 for ox, _oy in isl_spots):
                isl_spots.append((ix, iy)); break
    for ix, iy in isl_spots:
        iw = random.randint(24, 36); ih = random.randint(7, 10)
        for dx in range(-iw // 2, iw // 2 + 1):
            x = ix + dx
            if not (0 <= x < WORLD_W): continue
            t2 = int(ih * (1.0 - (abs(dx) / (iw / 2 + 0.001)) ** 2)) + 1
            for dy in range(t2):
                y = iy + dy
                if y >= WORLD_H: break
                w[x][y] = GRASS if dy == 0 else (DIRT if dy < 3 else STONE)
        # сундук с небесным лутом на острове
        cx_i = min(WORLD_W - 2, max(1, ix + random.choice((-1, 1)) * max(3, iw // 4)))
        if w[cx_i][iy] == GRASS and iy > 0 and w[cx_i][iy - 1] == AIR:
            w[cx_i][iy - 1] = CHEST
            gen_chests[(cx_i, iy - 1)] = generate_island_loot()
        # дерево рядом (если не занято сундуком)
        tx_i = min(WORLD_W - 2, max(1, ix + random.randint(-iw // 4, iw // 4)))
        if w[tx_i][iy] == GRASS and iy > 0 and w[tx_i][iy - 1] == AIR:
            plant_tree(w, tx_i, iy)
    return w, sy, biome, walls, gen_chests

def generate_chest_loot():
    loot = {GOLD_INGOT: random.randint(2, 8), IRON_INGOT: random.randint(3, 10)}
    r = random.random()
    if r < 0.2: loot[IRON_SWORD] = 1
    elif r < 0.3: loot[GOLD_SWORD] = 1
    elif r < 0.4: loot[BOW] = 1
    elif r < 0.5: loot[STAFF] = 1
    elif r < 0.6: loot[HEALTH_POTION] = random.randint(1, 3)
    elif r < 0.7: loot[MANA_POTION] = random.randint(1, 3)
    elif r < 0.8: loot[HERMES_BOOTS] = 1
    elif r < 0.9: loot[CLOUD_IN_A_BOTTLE] = 1
    else: loot[NIGHT_VISION] = 1
    return loot

def generate_island_loot():
    """Небесный лут: сундуки на летающих островах заметно богаче обычных."""
    loot = {GOLD_INGOT: random.randint(5, 10), DIAMOND: random.randint(2, 4),
            HEALTH_POTION: 3, TORCH: 10}
    if random.random() < 0.6: loot[HERMES_BOOTS] = 1
    if random.random() < 0.5: loot[CLOUD_IN_A_BOTTLE] = 1
    if random.random() < 0.4: loot[NIGHT_VISION] = 1
    if random.random() < 0.5: loot[GOLD_COIN] = random.randint(1, 3)
    return loot

def generate_dungeon_loot():
    """Усиленный лут для сундуков в подземельях."""
    loot = generate_chest_loot()
    loot[GOLD_INGOT] = loot.get(GOLD_INGOT, 0) + random.randint(3, 8)
    loot[DIAMOND] = random.randint(1, 3)
    if random.random() < 0.5: loot[SILVER_COIN] = random.randint(2, 6)
    if random.random() < 0.3: loot[GOLD_COIN] = 1
    if random.random() < 0.4: loot[HEALTH_POTION] = loot.get(HEALTH_POTION, 0) + 2
    return loot

# Сундуки структур (round12): ключи (tx,ty) — для ачивки «Кладоискатель».
# Заполняется при генерации мира, копируется в Game.reset().
STRUCTURE_CHESTS = set()

def generate_pyramid_loot():
    """Лут пирамиды: золото, песчаник, снаряжение исследователя."""
    loot = {GOLD_INGOT: random.randint(6, 12), SANDSTONE: random.randint(6, 14),
            HEALTH_POTION: 2}
    r = random.random()
    if r < 0.35: loot[HERMES_BOOTS] = 1
    elif r < 0.6: loot[DYNAMITE] = random.randint(1, 3)
    elif r < 0.8: loot[GOLD_SWORD] = 1
    else: loot[NIGHT_VISION] = 1
    if random.random() < 0.4: loot[GOLD_COIN] = 1
    if random.random() < 0.3: loot[STAR] = random.randint(2, 4)
    return loot

def generate_jungle_loot():
    """Лут храма джунглей: джунглевый меч, волокно, зелья."""
    loot = {FIBER: random.randint(8, 16), GOLD_INGOT: random.randint(4, 9),
            HEALTH_POTION: 2, MANA_POTION: 2}
    if random.random() < 0.5: loot[JUNGLE_SWORD] = 1
    if random.random() < 0.4: loot[STAFF] = 1
    if random.random() < 0.3: loot[CRYSTAL_SHARD] = random.randint(1, 3)
    if random.random() < 0.25: loot[GOLD_COIN] = 1
    return loot

def generate_ruin_loot():
    """Лут подводных руин: водное снаряжение и сокровища."""
    loot = {GOLD_INGOT: random.randint(5, 10), RUBY: random.randint(1, 3),
            HEALTH_POTION: 2}
    r = random.random()
    if r < 0.3: loot[WATER_BUCKET] = 1
    elif r < 0.55: loot[BOW] = 1
    elif r < 0.8: loot[CLOUD_IN_A_BOTTLE] = 1
    else: loot[MANA_FLOWER] = 1
    if random.random() < 0.35: loot[SILVER_COIN] = random.randint(3, 8)
    if random.random() < 0.2: loot[GOLD_COIN] = 1
    return loot

def generate_frozen_loot():
    """Лут замёрзших сундуков: ледяное оружие и припасы."""
    loot = {SNOW: random.randint(10, 20), GOLD_INGOT: random.randint(4, 9),
            HEALTH_POTION: 2}
    r = random.random()
    if r < 0.4: loot[SNOW_SWORD] = 1
    elif r < 0.6: loot[ICE] = random.randint(6, 12)
    elif r < 0.8: loot[HERMES_BOOTS] = 1
    else: loot[NIGHT_VISION] = 1
    if random.random() < 0.3: loot[MANA_POTION] = 2
    return loot

# ==================== КЛАССЫ ====================
# ==================== КРЕАТИВ: вкладки предметов ====================
CREATIVE_TABS = [
    ('Оружие', 'weapon', (210, 90, 90)), ('Инструменты', 'tool', (110, 170, 220)),
    ('Броня', 'armor', (190, 190, 90)), ('Блоки', 'block', (110, 190, 110)),
    ('Зелья', 'potion', (200, 120, 220)), ('Материалы', 'mat', (200, 160, 100)),
]
CREATIVE_STACK = 99   # «бесконечный» стак при взятии из креатива
_creative_cache = {}

def creative_items(cat):
    """Список id предметов вкладки креатива (считается один раз)."""
    if cat in _creative_cache: return _creative_cache[cat]
    if cat == 'block':
        ids = [bid for bid in sorted(BLOCKS) if bid != AIR and bid < 100 and BLOCKS[bid].get('color')]
    else:
        types = {
            'weapon': ('sword', 'bow', 'ammo', 'staff', 'book', 'throwable'),
            'tool': ('pick', 'bucket'),
            'armor': ('armor_helm', 'armor_chest', 'armor_legs', 'acc'),
            'potion': ('consumable', 'summon'),
            'mat': ('mat', 'coin', 'pet'),
        }[cat]
        ids = sorted(iid for iid, info in ITEMS.items() if info.get('type') in types)
    _creative_cache[cat] = ids
    return ids

class Inventory:
    def __init__(self, size=50):
        self.size = size; self.slots = [None]*size; self.selected = 0
        self.armor = {'helm': None, 'chest': None, 'legs': None}
        self.accessories = [None]*3
    def add(self, iid, cnt=1):
        for i in range(self.size):
            if self.slots[i] and self.slots[i][0] == iid:
                self.slots[i] = (iid, self.slots[i][1]+cnt); return True
        for i in range(self.size):
            if self.slots[i] is None:
                self.slots[i] = (iid, cnt); return True
        return False
    def remove(self, iid, cnt=1):
        if self.count(iid) < cnt: return False
        rem = cnt
        for i in range(self.size):
            if self.slots[i] and self.slots[i][0] == iid and rem > 0:
                c = self.slots[i][1]
                if c <= rem: self.slots[i] = None; rem -= c
                else: self.slots[i] = (iid, c-rem); rem = 0
        return True
    def count(self, iid): return sum(s[1] for s in self.slots if s and s[0] == iid)
    def get_selected(self):
        if 0 <= self.selected < 10: return self.slots[self.selected]
        return None
    def consume_selected(self):
        # креатив: предметы бесконечны и не расходуются (как в майнкрафте)
        if GAME is not None and getattr(GAME, 'mode', 'survival') == 'creative':
            return
        s = self.get_selected()
        if s:
            if s[1] <= 1: self.slots[self.selected] = None
            else: self.slots[self.selected] = (s[0], s[1]-1)
    def get_set_bonus(self):
        sets = {}
        for part in ('helm','chest','legs'):
            if self.armor[part]:
                s = ITEMS[self.armor[part]].get('set')
                if s: sets[s] = sets.get(s, 0) + 1
        for s, c in sets.items():
            if c == 3 and s in SET_BONUSES: return s, SET_BONUSES[s]
        return None, None

class Chest:
    def __init__(self, x, y, items=None):
        self.x, self.y = x, y
        # items — живой dict из self.chests (сейв/сеть); slots — стабильные слоты UI
        self.items = items if items is not None else {}
        self.slots = (list(self.items.items()) + [None] * 15)[:15]

class MeteorFall:
    """Метеорит: падает с неба после первого убитого босса; при ударе — кратер руды."""
    def __init__(self, tx):
        self.tx = tx
        self.x = tx * TILE + TILE // 2
        self.y = -80.0
        self.vy = 4.0
        self.dead = False
        self.trail = []
    def update(self, game):
        self.vy = min(26.0, self.vy + 0.35)
        self.y += self.vy
        self.trail.append((self.x + random.uniform(-7, 7), self.y - random.uniform(2, 26)))
        if len(self.trail) > 12: self.trail.pop(0)
        if random.random() < 0.85:
            game.particles.append(Particle(self.x + random.uniform(-10, 10), self.y - 8,
                random.uniform(-1.5, 1.5), random.uniform(-2.5, 0.5),
                random.choice(((255, 150, 40), (255, 90, 20), (255, 220, 90))), 42, 4, 0.04))
        gy = game.sy[min(WORLD_W - 1, max(0, self.tx))] * TILE
        if self.y >= gy - 2 * TILE:
            self._impact(game)
    def _impact(self, game):
        self.dead = True
        tx = self.tx; r = random.randint(5, 7)
        changed = []
        for dx in range(-r, r + 1):
            x = tx + dx
            if not (0 <= x < WORLD_W): continue
            for dy in range(-r, r + 1):
                y = game.sy[tx] + dy
                if not (0 <= y < WORLD_H): continue
                if dx * dx + dy * dy * 1.6 <= r * r:
                    b = game.world[x][y]
                    if b not in (AIR, WATER):
                        game.world[x][y] = METEOR
                        changed.append((x, y))
        game.light_dirty = True
        sounds.play('meteor')
        set_msg("Метеорит упал! Добудьте метеоритовую руду и скрафтите меч")
        for _ in range(60):
            game.particles.append(Particle(self.x + random.uniform(-46, 46),
                game.sy[tx] * TILE + random.uniform(-34, 8),
                random.uniform(-6, 6), random.uniform(-8, 0),
                random.choice(((255, 150, 40), (255, 90, 20), (130, 120, 112))), 70, 5))
        try:  # кратер виден и клиентам (в сетевой игре)
            if game.net.mode == 'host' and game.net.connected:
                for x2, y2 in changed:
                    game.net._bcast({'t': 'block', 'tx': x2, 'ty': y2, 'b': METEOR})
        except Exception:
            pass
    def draw(self, surf, camx, camy):
        for i, (tx2, ty2) in enumerate(self.trail):
            a = (i + 1) / len(self.trail)
            pygame.draw.circle(surf, (255, int(120 + 70 * a), 30), (int(tx2 - camx), int(ty2 - camy)), max(2, int(9 * a)))
        pygame.draw.circle(surf, (62, 56, 50), (int(self.x - camx), int(self.y - camy)), 10)
        pygame.draw.circle(surf, (255, 140, 40), (int(self.x - camx), int(self.y - camy)), 7)
        pygame.draw.circle(surf, (255, 225, 130), (int(self.x - camx), int(self.y - camy)), 3)

class StarFall:
    """Падающая звезда ночью: при ударе о землю даёт звезду — материал магии."""
    def __init__(self, tx):
        self.tx = tx
        self.x = tx * TILE + TILE // 2
        self.y = -40.0
        self.vy = 5.5
        self.vx = random.uniform(-1.2, 1.2)
        self.dead = False
        self.trail = []
    def update(self, game):
        self.vy = min(18.0, self.vy + 0.25)
        self.x += self.vx; self.y += self.vy
        self.trail.append((self.x, self.y))
        if len(self.trail) > 10: self.trail.pop(0)
        if random.random() < 0.6:
            game.particles.append(Particle(self.x + random.uniform(-4, 4), self.y + random.uniform(-14, 0),
                random.uniform(-0.6, 0.6), random.uniform(-1.5, 0.2),
                random.choice(((255, 240, 150), (255, 220, 90), (200, 235, 255))), 30, 3, 0.0))
        gy = game.sy[min(WORLD_W - 1, max(0, self.tx))] * TILE
        if self.y >= gy - TILE:
            self._impact(game)
    def _impact(self, game):
        self.dead = True
        tx = min(WORLD_W - 1, max(0, int(self.x // TILE)))
        gy = game.sy[tx]
        if game.world[tx][gy] == WATER:
            set_msg("Звезда упала в воду и растворилась...")
            return
        game._spawn_drop(tx * TILE + TILE // 2 - 8, gy * TILE - 16, STAR, 1)
        game.unlock('star')
        sounds.play('star')
        for _ in range(26):
            game.particles.append(Particle(self.x + random.uniform(-14, 14),
                gy * TILE - random.uniform(0, 10),
                random.uniform(-3, 3), random.uniform(-5, -1),
                random.choice(((255, 240, 150), (255, 220, 90), (255, 255, 220))), 50, 3))
    def draw(self, surf, camx, camy):
        for i, (tx2, ty2) in enumerate(self.trail):
            a = (i + 1) / len(self.trail)
            pygame.draw.circle(surf, (255, int(200 + 40 * a), int(90 + 90 * a)),
                               (int(tx2 - camx), int(ty2 - camy)), max(1, int(6 * a)))
        x0, y0 = int(self.x - camx), int(self.y - camy)
        pygame.draw.polygon(surf, (255, 245, 180), [(x0, y0 - 9), (x0 + 3, y0 - 3), (x0, y0 + 9), (x0 - 3, y0 - 3)])
        pygame.draw.circle(surf, (255, 255, 230), (x0, y0), 3)

class Particle:
    def __init__(self, x, y, vx, vy, color, life, size=3, grav=0.2):
        self.x, self.y = x, y; self.vx, self.vy = vx, vy
        self.color = color; self.life = life; self.max_life = life
        self.size = size; self.grav = grav
    def update(self):
        self.x += self.vx; self.y += self.vy
        self.vy += self.grav; self.vx *= 0.98; self.life -= 1
    def draw(self, surf, camx, camy):
        a = self.life / self.max_life; sz = max(1, int(self.size * a))
        pygame.draw.rect(surf, self.color, (self.x-camx, self.y-camy, sz, sz))

class Projectile:
    def __init__(self, x, y, vx, vy, dmg, color, owner='player', radius=6, life=120, piercing=False, gravity=0.0):
        self.x, self.y = x, y; self.vx, self.vy = vx, vy
        self.dmg = dmg; self.color = color; self.owner = owner
        self.radius = radius; self.life = life; self.piercing = piercing
        self.gravity = gravity; self.dead = False; self.trail = []
    def update(self, world):
        self.trail.append((self.x, self.y))
        if len(self.trail) > 5: self.trail.pop(0)
        self.x += self.vx; self.y += self.vy; self.vy += self.gravity; self.life -= 1
        if self.life <= 0: self.dead = True; return
        tx, ty = int(self.x // TILE), int(self.y // TILE)
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
            if BLOCKS[world[tx][ty]]['solid']: self.dead = True
        else: self.dead = True
    def draw(self, surf, camx, camy):
        for i, (tx, ty) in enumerate(self.trail):
            a = (i+1) / len(self.trail); r = max(1, int(self.radius * a * 0.7))
            pygame.draw.circle(surf, lighten(self.color, 40), (int(tx-camx), int(ty-camy)), r)
        pygame.draw.circle(surf, self.color, (int(self.x-camx), int(self.y-camy)), self.radius)
        pygame.draw.circle(surf, WHITE, (int(self.x-camx), int(self.y-camy)), max(1, self.radius//2))

class Enemy:
    _next_nid = 1
    def __init__(self, x, y, kind='slime', nid=None):
        self.x, self.y = x, y; self.vx, self.vy = 0, 0
        self.kind = kind; self.on_ground = False; self.hit_timer = 0; self.anim = 0
        self.shoot_cd = 0
        if nid is None:
            self.nid = Enemy._next_nid
            Enemy._next_nid += 1
        else:
            self.nid = nid
        if kind == 'slime':
            self.w, self.h = 28, 24; self.hp = self.maxhp = 30
            self.dmg = 8; self.speed = 1.2; self.xp = 15; self.color = (80, 200, 100)
        elif kind == 'zombie':
            self.w, self.h = 22, 44; self.hp = self.maxhp = 50
            self.dmg = 15; self.speed = 1.4; self.xp = 25; self.color = (80, 120, 60)
        elif kind == 'bat':
            self.w, self.h = 24, 20; self.hp = self.maxhp = 25
            self.dmg = 10; self.speed = 2.5; self.xp = 18; self.color = (80, 60, 100)
        elif kind == 'skeleton':
            self.w, self.h = 22, 46; self.hp = self.maxhp = 70
            self.dmg = 18; self.speed = 1.6; self.xp = 35; self.color = (220, 220, 200)
        elif kind == 'demon':
            self.w, self.h = 28, 40; self.hp = self.maxhp = 90
            self.dmg = 22; self.speed = 2.2; self.xp = 45; self.color = (180, 40, 80)
        elif kind == 'fire_slime':
            self.w, self.h = 30, 26; self.hp = self.maxhp = 55
            self.dmg = 16; self.speed = 1.5; self.xp = 28; self.color = (255, 100, 40)
        elif kind == 'crab':
            self.w, self.h = 30, 20; self.hp = self.maxhp = 45
            self.dmg = 13; self.speed = 1.1; self.xp = 25; self.color = (225, 120, 70)
        elif kind == 'piranha':
            self.w, self.h = 26, 16; self.hp = self.maxhp = 22
            self.dmg = 14; self.speed = 2.9; self.xp = 20; self.color = (150, 190, 70)
        elif kind == 'ice_slime':
            self.w, self.h = 28, 24; self.hp = self.maxhp = 38
            self.dmg = 12; self.speed = 2.0; self.xp = 20; self.color = (150, 220, 250)
        elif kind == 'glow_shroom':
            self.w, self.h = 26, 30; self.hp = self.maxhp = 42
            self.dmg = 10; self.speed = 0.9; self.xp = 25; self.color = (110, 230, 190)
        else:  # hardmode generic
            self.w, self.h = 30, 50; self.hp = self.maxhp = 120
            self.dmg = 30; self.speed = 2.0; self.xp = 60; self.color = (200, 60, 120)
    def _tiles_overlapping(self):
        return (int(self.x // TILE), int((self.x + self.w - 1) // TILE),
                int(self.y // TILE), int((self.y + self.h - 1) // TILE))
    def _solid_at(self, world, tx, ty):
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H: return BLOCKS[world[tx][ty]]['solid']
        return True
    def _collide_x(self, world):
        if self.vx == 0: return
        tx1, tx2, ty1, ty2 = self._tiles_overlapping()
        if self.vx > 0:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx2, ty): self.x = tx2*TILE - self.w; self.vx = 0; return
        else:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx1, ty): self.x = (tx1+1)*TILE; self.vx = 0; return
    def _collide_y(self, world):
        tx1, tx2, ty1, ty2 = self._tiles_overlapping()
        if self.vy > 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2): self.y = ty2*TILE - self.h; self.on_ground = True; self.vy = 0; return
        elif self.vy < 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty1): self.y = (ty1+1)*TILE; self.vy = 0; return
        else:
            # стоим ровно на опоре: тайл сразу под ногами — держим on_ground
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2 + 1) and abs((ty2 + 1) * TILE - (self.y + self.h)) < 1.5:
                    self.on_ground = True
                    break
    def update(self, world, player, projectiles):
        if self.hit_timer > 0: self.hit_timer -= 1
        self.anim += 1; self.vy += GRAVITY
        if self.vy > 15: self.vy = 15
        dx = player.x - self.x; dy = player.y - self.y
        if self.shoot_cd > 0: self.shoot_cd -= 1
        if self.kind == 'slime' or self.kind == 'fire_slime':
            if self.on_ground and abs(dx) < 400:
                if abs(dx) > 30: self.vx = self.speed * (1 if dx > 0 else -1)
                else: self.vx *= 0.8
                if random.random() < 0.02: self.vy = -8
        elif self.kind == 'zombie' or self.kind == 'skeleton':
            if abs(dx) < 500: self.vx = self.speed * (1 if dx > 0 else -1)
            # скелет стреляет костями
            if self.kind == 'skeleton' and abs(dx) < 350 and self.shoot_cd <= 0 and abs(dy) < 120:
                ang = math.atan2(dy, dx)
                projectiles.append(Projectile(
                    self.x + self.w/2, self.y + self.h/2,
                    math.cos(ang)*7, math.sin(ang)*7,
                    self.dmg // 2, (230, 230, 210), 'enemy', 5, 90))
                self.shoot_cd = 90
        elif self.kind == 'crab':
            # снуёт по пляжу; к игроку идёт, только если тот близко
            if not hasattr(self, 'wander_dir'): self.wander_dir = random.choice((-1, 1))
            if abs(dx) < 220: self.wander_dir = 1 if dx > 0 else -1
            elif self.on_ground and self.anim % 140 == 0 and random.random() < 0.5:
                self.wander_dir = -self.wander_dir
            self.vx = self.speed * self.wander_dir
        elif self.kind == 'ice_slime':
            # скользкий: сохраняет инерцию, разгоняется как шайба
            if self.on_ground and abs(dx) < 400:
                self.vx += self.speed * (1 if dx > 0 else -1) * 0.08
                self.vx = max(-self.speed, min(self.speed, self.vx))
                if random.random() < 0.015: self.vy = -7
            elif self.on_ground:
                self.vx *= 0.96
        elif self.kind == 'piranha':
            # в воде преследует; выброшенная на берег трепыхается и гибнет
            cwx, cwy = int((self.x + self.w / 2) // TILE), int((self.y + self.h / 2) // TILE)
            in_water = (0 <= cwx < WORLD_W and 0 <= cwy < WORLD_H
                        and world[cwx][cwy] == WATER)
            if in_water:
                dist = math.hypot(dx, dy)
                if dist < 480:
                    d = max(1.0, dist)
                    self.vx = dx / d * self.speed
                    self.vy = dy / d * self.speed * 0.7
                else:
                    self.vx = math.sin(self.anim * 0.02) * self.speed * 0.4
                    self.vy = math.cos(self.anim * 0.017) * 0.6
                self.flop_timer = 0
            else:
                self.vx = 0.6 * (1 if (self.anim // 30) % 2 else -1)
                self.flop_timer = getattr(self, 'flop_timer', 0) + 1
                if self.flop_timer > 240: self.hp = 0
        elif self.kind == 'glow_shroom':
            # парящий светящийся гриб: медленно дрейфует к игроку в пещерах
            dist = math.hypot(dx, dy)
            if dist < 380:
                d = max(1.0, dist)
                self.vx = dx / d * self.speed
            else:
                self.vx = math.sin(self.anim * 0.01) * 0.4
            self.vy = math.sin(self.anim * 0.03) * 0.8  # парение: гравитацию гасим
        elif self.kind == 'bat' or self.kind == 'demon':
            dist = math.hypot(dx, dy)
            if dist < 650:
                self.vx = self.speed * (1 if dx > 0 else -1) * (0.6 if self.kind == 'bat' else 0.8)
                self.vy = max(-4, min(4, dy * 0.025)) + math.sin(pygame.time.get_ticks()*0.005) * 0.6
            if self.kind == 'demon' and abs(dx) < 400 and self.shoot_cd <= 0:
                ang = math.atan2(dy, dx)
                projectiles.append(Projectile(
                    self.x + self.w/2, self.y + self.h/2,
                    math.cos(ang)*6, math.sin(ang)*6,
                    self.dmg // 2, (255, 80, 40), 'enemy', 6, 100))
                self.shoot_cd = 75
        else:
            self.vx = self.speed * (1 if dx > 0 else -1)
        old_vx = self.vx
        self.x += self.vx; self._collide_x(world)
        if self.kind == 'crab' and old_vx != 0 and self.vx == 0:
            self.wander_dir = -getattr(self, 'wander_dir', 1)  # упёрся в стену — разворот
        self.y += self.vy; self.on_ground = False; self._collide_y(world)
        self.x = max(0, min(self.x, WORLD_W * TILE - self.w))
        self.y = max(0, min(self.y, WORLD_H * TILE - self.h))
        if self.y >= WORLD_H * TILE - self.h - 1: self.hp = 0
        if pygame.Rect(self.x, self.y, self.w, self.h).colliderect(pygame.Rect(player.x, player.y, player.w, player.h)) and player.invuln <= 0:
            player.take_damage(self.dmg)
    def take_damage(self, dmg, kb=(0,0)):
        self.hp -= dmg; self.hit_timer = 10; self.x += kb[0]; self.y += kb[1]
        return self.hp <= 0
    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        flash = self.hit_timer > 0 and (self.hit_timer // 3) % 2 == 0
        col = WHITE if flash else self.color
        cd = col if flash else darken(self.color, 40)   # тень тела
        cl = col if flash else lighten(self.color, 45)  # блик
        wob = int(2 * math.sin(self.anim * 0.15))       # покачивание
        # тень на земле (летучим — под телом в воздухе)
        sh = pygame.Surface((self.w + 10, 7), pygame.SRCALPHA)
        pygame.draw.ellipse(sh, (0, 0, 0, 80), (0, 0, self.w + 10, 7))
        surf.blit(sh, (x - 5, y + self.h - 3))
        blink = (self.anim % 210) < 8  # периодическое моргание
        if self.kind == 'slime' or self.kind == 'fire_slime':
            # squash по вертикали: сплющивается при прыжке/падении
            sq = max(-4, min(4, int(self.vy)))
            hm = abs(sq)
            bx = x - hm // 3; by = y + (self.h - (self.h - hm)) - 1
            bw_ = self.w + hm // 2; bh_ = self.h - hm
            # тело с градиентом: нижняя тень, верхний блик
            pygame.draw.ellipse(surf, cd, (bx, by + 2, bw_, bh_ - 1))
            pygame.draw.ellipse(surf, col, (bx + 1, by + 1 + wob // 2, bw_ - 2, bh_ - 4))
            pygame.draw.ellipse(surf, cl, (bx + 3, by + 2 + wob // 2, bw_ // 2 - 2, bh_ // 3))
            # глаза со зрачками (смотрят в сторону движения)
            look = 1 if self.vx > 0.1 else (-1 if self.vx < -0.1 else 0)
            for ex in (bx + 8, bx + bw_ - 10):
                if blink:
                    pygame.draw.line(surf, (25, 35, 30), (ex - 3, by + 11), (ex + 3, by + 11), 2)
                else:
                    pygame.draw.circle(surf, WHITE, (ex, by + 11), 4)
                    pygame.draw.circle(surf, (25, 35, 30), (ex + look, by + 11), 2)
            pygame.draw.arc(surf, cd, (bx + bw_ // 2 - 4, by + 13, 8, 6), 3.4, 6.0, 1)  # ротик
            if self.kind == 'fire_slime':
                pygame.draw.circle(surf, (255, 220, 80), (bx + bw_ // 2, by + 4 + wob // 2), 4)
                pygame.draw.circle(surf, (255, 160, 40), (bx + bw_ // 2, by + 4 + wob // 2), 2)
                for _ in range(2):
                    px_ = bx + random.randint(4, bw_ - 4)
                    pygame.draw.rect(surf, (255, 190, 60), (px_, by + random.randint(2, bh_ - 4), 2, 2))
        elif self.kind == 'zombie':
            # ноги-шаги
            step = int(math.sin(self.anim * 0.25) * 3)
            pygame.draw.rect(surf, darken(col, 30), (x+3, y+32, 6, 12 - abs(step)))
            pygame.draw.rect(surf, darken(col, 30), (x+self.w-9, y+32, 6, 12 - abs(step)))
            # задняя рука (в противофазе с передней)
            arm_back_y = y + 16 - step
            pygame.draw.rect(surf, darken(col, 45), (x+self.w-1, arm_back_y, 9, 5))
            pygame.draw.circle(surf, darken((150, 180, 130), 30), (x+self.w+8, arm_back_y+2), 3)
            # торс в лохмотьях
            pygame.draw.rect(surf, col, (x, y+12, self.w, 22))
            for i in range(3):  # рваный низ рубахи
                pygame.draw.rect(surf, (28, 34, 22), (x + 2 + i*7, y+32, 4, 3))
            pygame.draw.rect(surf, cl, (x+1, y+12, self.w-2, 3))
            # пятна гнили на рубахе
            for gx, gy in ((x+5, y+18), (x+self.w-9, y+24)):
                pygame.draw.rect(surf, (36, 44, 28), (gx, gy, 4, 3))
            # руки вытянуты вперед, качаются
            arm_y = y + 16 + step
            pygame.draw.rect(surf, col, (x-8, arm_y, 9, 5))
            pygame.draw.rect(surf, cl, (x-8, arm_y, 9, 2))
            pygame.draw.circle(surf, (150, 180, 130), (x-8, arm_y+2), 3)   # кисть
            # голова
            pygame.draw.circle(surf, (150, 180, 130), (x+self.w//2, y+7), 8)
            pygame.draw.rect(surf, (55, 70, 45), (x+self.w//2-8, y, 16, 5))  # всклокоченные волосы
            px_ = x+self.w//2
            if blink:
                pygame.draw.line(surf, (30, 20, 20), (px_-5, y+7), (px_-1, y+7), 2)
                pygame.draw.line(surf, (30, 20, 20), (px_+1, y+7), (px_+5, y+7), 2)
            else:
                pygame.draw.circle(surf, (200, 220, 200), (px_-3, y+7), 2)
                pygame.draw.circle(surf, (200, 220, 200), (px_+3, y+7), 2)
                pygame.draw.circle(surf, (30, 20, 20), (px_-3, y+7), 1)
                pygame.draw.circle(surf, (30, 20, 20), (px_+3, y+7), 1)
            pygame.draw.line(surf, (40, 30, 25), (px_-3, y+12), (px_+3, y+12), 1)  # рот
        elif self.kind == 'skeleton':
            bone = col; bone_d = (185, 185, 165)
            step = int(math.sin(self.anim * 0.3) * 2)
            # ноги-кости
            pygame.draw.line(surf, bone_d, (x+7, y+34), (x+5, y+46+step), 2)
            pygame.draw.line(surf, bone_d, (x+self.w-7, y+34), (x+self.w-5, y+46-step), 2)
            # таз
            pygame.draw.rect(surf, bone, (x+5, y+30, self.w-10, 6))
            # позвоночник + рёбра
            pygame.draw.line(surf, bone, (x+self.w//2, y+12), (x+self.w//2, y+31), 2)
            for ry in range(15, 29, 4):
                pygame.draw.line(surf, bone_d, (x+3, ry), (x+self.w-3, ry), 1)
            # руки
            pygame.draw.line(surf, bone_d, (x+3, y+15), (x-3, y+22+step), 2)
            pygame.draw.line(surf, bone_d, (x+self.w-3, y+15), (x+self.w+3, y+22-step), 2)
            # череп с глазницами и челюстью
            pygame.draw.circle(surf, (240, 240, 230), (x+self.w//2, y+8), 9)
            pygame.draw.rect(surf, (240, 240, 230), (x+self.w//2-5, y+12, 10, 5))  # челюсть
            for i in range(3): pygame.draw.line(surf, bone_d, (x+self.w//2-3+i*3, y+13), (x+self.w//2-3+i*3, y+16), 1)
            pygame.draw.ellipse(surf, (20, 15, 15), (x+self.w//2-6, y+5, 5, 4))
            pygame.draw.ellipse(surf, (20, 15, 15), (x+self.w//2+1, y+5, 5, 4))
            px_ = x+self.w//2
            pygame.draw.circle(surf, (255, 80, 40), (px_-3, y+7), 1)  # тлеющие глазницы
            pygame.draw.circle(surf, (255, 80, 40), (px_+3, y+7), 1)
            pygame.draw.line(surf, bone_d, (px_-4, y+3), (px_+4, y+3), 1)  # носовая кость
        elif self.kind == 'bat' or self.kind == 'demon':
            # летучая мышь: пухлое меховое тельце, длинные уши, машущие перепончатые крылья
            flap = math.sin(self.anim * 0.35)
            lift = int(flap * 5)                       # взмах крыла вверх-вниз
            spread = int(6 + abs(flap) * 4)            # размах меняется при махе
            cx6 = x + self.w // 2
            body_h = min(self.h, 22)
            wroot = y + body_h // 2 - 2                # высота корня крыльев (плечо)
            for side in (-1, 1):
                wrx = cx6 + side * 5                   # корень крыла у плеча
                tipx = wrx + side * (8 + spread)       # кончик крыла
                tipy = wroot - 6 - lift
                midx = wrx + side * (7 + spread // 2)
                midy = wroot - 2 - lift // 2
                # перепонка двумя дугами с зубчатой нижней кромкой
                pygame.draw.polygon(surf, cd, [
                    (wrx, wroot - 2), (midx, midy), (tipx, tipy),
                    (tipx - side * 3, wroot + 3 - lift // 3),
                    (wrx + side * 2, wroot + 6)])
                pygame.draw.line(surf, darken(cd, 35), (wrx, wroot - 1), (midx, midy), 1)   # плечевая кость
                pygame.draw.line(surf, darken(cd, 35), (midx, midy), (tipx, tipy), 1)       # кость кончика
                pygame.draw.line(surf, darken(cd, 35), (wrx, wroot + 1),
                                 (tipx - side * 3, wroot + 3 - lift // 3), 1)               # нижняя кость
            # тельце: меховой градиент и светлое брюшко
            bw = 15 if self.kind == 'bat' else 18
            pygame.draw.ellipse(surf, cd, (cx6 - bw // 2, y + body_h // 2 - 5, bw, body_h - 4))
            pygame.draw.ellipse(surf, col, (cx6 - bw // 2 + 1, y + body_h // 2 - 6, bw - 2, body_h - 5))
            pygame.draw.ellipse(surf, lighten(col, 40), (cx6 - bw // 2 + 3, y + body_h // 2, bw - 6, body_h - 9))
            # голова
            head_y = y + body_h // 2 - 6
            pygame.draw.circle(surf, col, (cx6, head_y + 3), 7)
            pygame.draw.circle(surf, cd, (cx6, head_y + 3), 7, 1)
            # длинные уши с розовой внутренностью
            ear_col = lighten(col, 55)
            pygame.draw.polygon(surf, col, [(cx6 - 7, head_y + 1), (cx6 - 9, head_y - 8), (cx6 - 2, head_y - 1)])
            pygame.draw.polygon(surf, col, [(cx6 + 7, head_y + 1), (cx6 + 9, head_y - 8), (cx6 + 2, head_y - 1)])
            pygame.draw.polygon(surf, ear_col, [(cx6 - 6, head_y), (cx6 - 7, head_y - 5), (cx6 - 3, head_y - 1)])
            pygame.draw.polygon(surf, ear_col, [(cx6 + 6, head_y), (cx6 + 7, head_y - 5), (cx6 + 3, head_y - 1)])
            # глаза-бусины с красным зрачком и клыки
            pygame.draw.circle(surf, WHITE, (cx6 - 3, head_y + 3), 2)
            pygame.draw.circle(surf, WHITE, (cx6 + 3, head_y + 3), 2)
            pygame.draw.circle(surf, (200, 40, 40), (cx6 - 3, head_y + 3), 1)
            pygame.draw.circle(surf, (200, 40, 40), (cx6 + 3, head_y + 3), 1)
            pygame.draw.polygon(surf, WHITE, [(cx6 - 3, head_y + 8), (cx6 - 2, head_y + 11), (cx6 - 1, head_y + 8)])
            pygame.draw.polygon(surf, WHITE, [(cx6 + 1, head_y + 8), (cx6 + 2, head_y + 11), (cx6 + 3, head_y + 8)])
            if self.kind == 'demon':  # демон: рога, глаза-угли, хвост-огонь
                pygame.draw.polygon(surf, (50, 12, 16), [(cx6 - 6, head_y - 1), (cx6 - 11, head_y - 12), (cx6 - 1, head_y - 3)])
                pygame.draw.polygon(surf, (50, 12, 16), [(cx6 + 6, head_y - 1), (cx6 + 11, head_y - 12), (cx6 + 1, head_y - 3)])
                pygame.draw.circle(surf, (255, 200, 60), (cx6 - 3, head_y + 3), 2)
                pygame.draw.circle(surf, (255, 200, 60), (cx6 + 3, head_y + 3), 2)
                flame_x = cx6 + int(math.sin(self.anim * 0.2) * 3)
                pygame.draw.polygon(surf, (255, 150, 40), [(flame_x, y + body_h + 2), (flame_x - 3, y + body_h + 8),
                                                           (flame_x, y + body_h + 6), (flame_x + 3, y + body_h + 8)])
        elif self.kind == 'crab':

            step = int(math.sin(self.anim * 0.2) * 2)
            # панцирь с бликом и точками
            pygame.draw.ellipse(surf, cd, (x, y + 3, self.w, self.h - 2))
            pygame.draw.ellipse(surf, col, (x + 1, y + 2, self.w - 2, self.h - 4))
            pygame.draw.ellipse(surf, cl, (x + 5, y + 4, self.w // 2 - 2, self.h // 3))
            for dx4, dy4 in ((8, 8), (15, 6), (21, 10)):
                pygame.draw.circle(surf, cd, (x + dx4, y + dy4), 1)
            # глаза на стебельках
            look = 1 if self.vx > 0.1 else (-1 if self.vx < -0.1 else 0)
            for ex in (x + self.w // 2 - 4 + look, x + self.w // 2 + 4 + look):
                pygame.draw.line(surf, cd, (ex, y + 5), (ex, y + 2), 1)
                pygame.draw.circle(surf, WHITE, (ex, y + 1), 2)
                pygame.draw.circle(surf, (20, 20, 25), (ex, y + 1), 1)
            # клешни по бокам, раскрываются при ходьбе
            claw_o = 2 + abs(step)
            for side in (-1, 1):
                bx5 = x + (self.w if side > 0 else 0) + side * 3
                pygame.draw.polygon(surf, col, [(bx5, y + 10), (bx5 + side * 7, y + 8 - claw_o),
                                                (bx5 + side * 7, y + 13 + claw_o // 2)])
                pygame.draw.polygon(surf, cd, [(bx5, y + 12), (bx5 + side * 6, y + 11),
                                               (bx5 + side * 6, y + 16)])
            # ножки
            for i in range(3):
                lx = x + 5 + i * 8
                pygame.draw.line(surf, cd, (lx, y + self.h - 2), (lx + step, y + self.h + 2), 2)
        elif self.kind == 'piranha':
            face = 1 if self.vx >= 0 else -1
            tail = int(math.sin(self.anim * 0.3) * 3)
            # хвост
            pygame.draw.polygon(surf, cd, [(x - 6 * face, y + 2 + tail), (x - 6 * face, y + self.h - 2 - tail),
                                           (x + face, y + self.h // 2)])
            # тело
            pygame.draw.ellipse(surf, cd, (x + 1, y + 1, self.w - 2, self.h - 2))
            pygame.draw.ellipse(surf, col, (x + 2, y + 2, self.w - 4, self.h - 4))
            pygame.draw.ellipse(surf, cl, (x + 5, y + 4, self.w // 2 - 2, 4))
            # спинной плавник
            pygame.draw.polygon(surf, cd, [(x + self.w // 2 - 3, y + 2), (x + self.w // 2 + 3, y + 2),
                                           (x + self.w // 2, y - 3)])
            # злой глаз и зубастая пасть
            exx = x + self.w - 8 if face > 0 else x + 8
            pygame.draw.circle(surf, WHITE, (exx, y + 6), 3)
            pygame.draw.circle(surf, (200, 30, 30), (exx + face, y + 6), 1)
            my6 = y + self.h - 5
            pygame.draw.line(surf, (240, 240, 230), (exx - face * 2, my6), (exx + face * 3, my6 + 1), 2)
            for i in range(3):
                pygame.draw.line(surf, WHITE, (exx - face * 2 + face * i * 2, my6),
                                 (exx - face * 2 + face * i * 2, my6 + 3), 1)
        elif self.kind == 'ice_slime':
            sq = max(-4, min(4, int(self.vy)))
            hm = abs(sq)
            bx = x - hm // 3; by = y + 1
            bw_ = self.w + hm // 2; bh_ = self.h - hm
            pygame.draw.ellipse(surf, cd, (bx, by + 2, bw_, bh_ - 1))
            pygame.draw.ellipse(surf, col, (bx + 1, by + 1 + wob // 2, bw_ - 2, bh_ - 4))
            pygame.draw.ellipse(surf, cl, (bx + 3, by + 2 + wob // 2, bw_ // 2 - 2, bh_ // 3))
            # ледяные наросты и сосульки
            for cx5, cy5 in ((bx + 5, by + 3), (bx + bw_ - 9, by + 2), (bx + bw_ // 2, by + 1)):
                pygame.draw.polygon(surf, (240, 250, 255), [(cx5, cy5 + 4), (cx5 + 3, cy5), (cx5 + 6, cy5 + 4)])
            for cx5 in (bx + 6, bx + bw_ - 9):
                pygame.draw.polygon(surf, cl, [(cx5, by + bh_ - 3), (cx5 + 3, by + bh_ - 3),
                                               (cx5 + 1, by + bh_ + 3)])
            look = 1 if self.vx > 0.1 else (-1 if self.vx < -0.1 else 0)
            for ex in (bx + 8, bx + bw_ - 10):
                pygame.draw.circle(surf, WHITE, (ex, by + 11), 4)
                pygame.draw.circle(surf, (40, 70, 110), (ex + look, by + 11), 2)
        elif self.kind == 'glow_shroom':
            bob7 = int(math.sin(self.anim * 0.05) * 2)
            y += bob7
            # мягкое свечение вокруг
            glow_s = pygame.Surface((self.w + 30, self.h + 26), pygame.SRCALPHA)
            pygame.draw.ellipse(glow_s, (120, 255, 210, 38), (0, 0, self.w + 30, self.h + 26))
            surf.blit(glow_s, (x - 15, y - 12))
            # ножка и светящаяся шляпка
            pygame.draw.rect(surf, (210, 225, 235), (x + self.w // 2 - 4, y + 12, 8, self.h - 12))
            pygame.draw.ellipse(surf, cd, (x - 2, y + 2, self.w + 4, 14))
            pygame.draw.ellipse(surf, col, (x - 1, y + 1, self.w + 2, 12))
            pygame.draw.ellipse(surf, lighten(col, 70), (x + 3, y + 3, self.w // 2, 5))
            for _ in range(2):  # парящие искры
                pygame.draw.rect(surf, (180, 255, 230),
                                 (x + random.randint(0, self.w), y + random.randint(-8, self.h), 2, 2))
            pygame.draw.circle(surf, WHITE, (x + self.w // 2 - 3, y + 17), 2)
            pygame.draw.circle(surf, WHITE, (x + self.w // 2 + 3, y + 17), 2)
        else:  # хардмодный жнец
            # парящий призрак: капюшон + развевающийся низ + светящиеся глаза
            hover = int(math.sin(self.anim * 0.08) * 2)
            y += hover
            pygame.draw.ellipse(surf, cd, (x+2, y+18, self.w-4, 26))
            pygame.draw.ellipse(surf, (45, 20, 55), (x, y+2, self.w, 30))
            pygame.draw.ellipse(surf, (60, 28, 72), (x+3, y+4, self.w-6, 24))
            pygame.draw.circle(surf, (30, 12, 40), (x+self.w//2, y+14), 8)  # лицо-тень
            pygame.draw.circle(surf, (140, 80, 255), (x+self.w//2-4, y+13), 2)
            pygame.draw.circle(surf, (140, 80, 255), (x+self.w//2+4, y+13), 2)
            # коса-серп
            pygame.draw.line(surf, (120, 100, 130), (x+self.w-2, y+8), (x+self.w+8, y+34), 2)
            pygame.draw.arc(surf, (200, 210, 230), (x+self.w-2, y, 14, 12), 1.6, 4.6, 2)
            for i in range(4):  # рваный низ
                fx = x + 3 + i * 7
                pygame.draw.polygon(surf, (50, 24, 62), [(fx, y+26), (fx+3, y+34+hover), (fx+6, y+26)])
        hp_frac = max(0, self.hp / self.maxhp)
        pygame.draw.rect(surf, (40, 0, 0), (x, y-8, self.w, 4))
        pygame.draw.rect(surf, (220, 60, 60), (x, y-8, int(self.w*hp_frac), 4))

class Boss:
    def __init__(self, x, y, kind='eye'):
        self.x, self.y = x, y; self.vx, self.vy = 0, 0
        self.kind = kind; self.phase = 1; self.hit_timer = 0; self.attack_timer = 0
        self.xp = 500; self.anim = 0
        if kind == 'eye':
            self.w, self.h = 140, 140; self.hp = self.maxhp = 1200
            self.dmg = 25; self.name = "Глаз Ктулху"
        elif kind == 'skeletron':
            self.w, self.h = 120, 140; self.hp = self.maxhp = 1500
            self.dmg = 30; self.name = "Скелетрон"
        elif kind == 'slime_king':
            self.w, self.h = 160, 140; self.hp = self.maxhp = 1000
            self.dmg = 28; self.name = "Король слизней"
        elif kind == 'worm':
            self.w, self.h = 34, 34; self.hp = self.maxhp = 2600
            self.dmg = 32; self.name = "Пожиратель миров"
            self.xp = 800
            # цепочка сегментов: segs[0] — голова, остальные тянутся следом
            self.seg_n = 26
            self.segs = [[x + self.w / 2, y + self.h / 2] for _ in range(self.seg_n)]
            self.target_angle = 0.0
        else:  # Стенка Плоти: высокая тонкая «стена» во весь экран, как в террарии
            self.w, self.h = 90, 560; self.hp = self.maxhp = 4000
            self.dmg = 45; self.name = "Стенка Плоти"
    def update(self, world, player, projectiles):
        if self.hit_timer > 0: self.hit_timer -= 1
        self.anim += 1
        dx = (player.x + player.w/2) - (self.x + self.w/2); dy = (player.y + player.h/2) - (self.y + self.h/2)
        dist = math.hypot(dx, dy)
        if self.kind == 'worm':
            # червь: голова ведёт с ограниченной скоростью поворота, сегменты следуют;
            # сквозь породу проходит, ускоряется по мере урона
            spd = 4.6 + (1.0 - max(0.0, self.hp / self.maxhp)) * 3.4
            ta = math.atan2(dy, dx)
            cur = math.atan2(math.sin(self.target_angle), math.cos(self.target_angle))
            diff = abs((ta - cur + math.pi) % (2 * math.pi) - math.pi)
            if diff > 1e-4:
                sgn = 1 if math.sin(ta - cur) >= 0 else -1
                cur += sgn * min(0.055, diff)
            self.target_angle = cur
            nx = self.x + self.w/2 + math.cos(cur) * spd
            ny = self.y + self.h/2 + math.sin(cur) * spd
            ny = max(40, min(WORLD_H * TILE - 60, ny))
            nx = max(20, min(WORLD_W * TILE - 20, nx))
            self.x = nx - self.w / 2; self.y = ny - self.h / 2
            segs = self.segs
            segs[0][0], segs[0][1] = nx, ny
            follow = TILE * 1.05
            for i in range(1, len(segs)):
                px7, py7 = segs[i - 1]
                ddx, ddy = px7 - segs[i][0], py7 - segs[i][1]
                d = math.hypot(ddx, ddy) or 1.0
                segs[i][0] = px7 - ddx / d * follow
                segs[i][1] = py7 - ddy / d * follow
            # контакт с игроком: голова больнее, тело слабее
            if player.invuln <= 0:
                prect = pygame.Rect(player.x, player.y, player.w, player.h)
                for i, (sgx, sgy) in enumerate(segs):
                    r = 17 if i == 0 else 12
                    if pygame.Rect(sgx - r, sgy - r, r * 2, r * 2).colliderect(prect):
                        player.take_damage(self.dmg if i == 0 else self.dmg // 2)
                        break
            # в ярости (меньше 30% HP) плюётся кислотой
            if self.hp < self.maxhp * 0.3 and random.random() < 0.03:
                ang = math.atan2(dy, dx)
                projectiles.append(Projectile(nx, ny, math.cos(ang) * 7, math.sin(ang) * 7,
                    self.dmg // 2, (150, 220, 90), 'enemy', 6, 110))
            return
        if self.kind == 'wall':
            # Стенка Плоти (как в террарии): движется на игрока по горизонтали,
            # ускоряется по мере урона; вертикаль догоняет, чтобы не «перепрыгнуть».
            hp_frac = max(0.0, self.hp / self.maxhp)
            speed = 2.0 + (1.0 - hp_frac) * 7.5  # 2.0 → 9.5 px/тик
            self.vx = (1 if dx > 0 else -1) * speed
            self.vy = max(-2.0, min(2.0, dy * 0.02))
            self.x += self.vx; self.y += self.vy
            self.x = max(0, min(self.x, WORLD_W * TILE - self.w)); self.y = max(0, min(self.y, WORLD_H * TILE - self.h))
            if pygame.Rect(self.x, self.y, self.w, self.h).colliderect(pygame.Rect(player.x, player.y, player.w, player.h)) and player.invuln <= 0:
                player.take_damage(self.dmg); player.vy = -8 if player.y < self.y else 8
            if random.random() < 0.02:
                ang = math.atan2(dy, dx)
                projectiles.append(Projectile(self.x + self.w/2, self.y + self.h/2,
                    math.cos(ang)*6, math.sin(ang)*6, self.dmg//2, (200,50,200), 'enemy', 6, 120))
            return
        if self.hp < self.maxhp * 0.5 and self.phase == 1:
            self.phase = 2; self.dmg = int(self.dmg * 1.4)
        if self.phase == 1:
            if dist > 180:
                self.vx += dx * 0.001; self.vy += dy * 0.001
            else:
                self.vx *= 0.9; self.vy *= 0.9
            self.vx = max(-4, min(4, self.vx)); self.vy = max(-4, min(4, self.vy))
        else:
            self.attack_timer += 1
            if self.attack_timer > 90:
                self.attack_timer = 0; d = max(1, dist)
                self.vx = dx/d * 12; self.vy = dy/d * 12
            self.vx *= 0.96; self.vy *= 0.96
        self.x += self.vx; self.y += self.vy
        self.x = max(0, min(self.x, WORLD_W * TILE - self.w)); self.y = max(0, min(self.y, WORLD_H * TILE - self.h))
        if pygame.Rect(self.x, self.y, self.w, self.h).colliderect(pygame.Rect(player.x, player.y, player.w, player.h)) and player.invuln <= 0:
            player.take_damage(self.dmg); player.vy = -8 if player.y < self.y else 8
        if random.random() < 0.02:
            ang = math.atan2(dy, dx)
            projectiles.append(Projectile(self.x + self.w/2, self.y + self.h/2,
                math.cos(ang)*6, math.sin(ang)*6, self.dmg//2, (200,50,200), 'enemy', 6, 120))
    def hit_points(self):
        """Центры точек попадания: у червя — все сегменты, у прочих — центр."""
        if self.kind == 'worm':
            return [(sgx, sgy) for sgx, sgy in self.segs]
        return [(self.x + self.w / 2, self.y + self.h / 2)]
    def take_damage(self, dmg, _=None):
        self.hp -= dmg; self.hit_timer = 8; return self.hp <= 0
    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        if self.kind == 'worm':
            flash = self.hit_timer > 0 and (self.hit_timer // 3) % 2 == 0
            head_col = (255, 130, 165) if flash else (150, 60, 90)
            body_col = (255, 110, 145) if flash else (120, 45, 75)
            dark = (70, 25, 45)
            segs = self.segs
            # тело с хвоста, голова поверх; радиус сужается к хвосту
            for i in range(len(segs) - 1, 0, -1):
                r = max(6, 13 - i // 3)
                sx8, sy8 = int(segs[i][0] - camx), int(segs[i][1] - camy)
                pygame.draw.circle(surf, dark, (sx8, sy8), r + 2)
                pygame.draw.circle(surf, body_col, (sx8, sy8), r)
                pygame.draw.circle(surf, dark, (sx8, sy8), r, 1)
                if i % 2 == 0:  # бугорки-щитки
                    pygame.draw.circle(surf, (200, 80, 110) if not flash else WHITE,
                                       (sx8, sy8), max(2, r // 3))
            hx, hy = int(segs[0][0] - camx), int(segs[0][1] - camy)
            pygame.draw.circle(surf, dark, (hx, hy), 20)
            pygame.draw.circle(surf, head_col, (hx, hy), 17)
            for side in (-1, 1):  # глаза
                pygame.draw.circle(surf, (255, 240, 120), (hx + side * 6, hy - 5), 3)
                pygame.draw.circle(surf, (40, 10, 20), (hx + side * 6, hy - 5), 1)
            # раскрытая пасть по направлению движения
            ma = self.target_angle
            mx8, my8 = hx + int(math.cos(ma) * 11), hy + int(math.sin(ma) * 11)
            pygame.draw.circle(surf, (30, 8, 16), (mx8, my8), 7)
            for k in range(4):  # зубы по кругу пасти
                ta8 = ma + k * 1.5 - 2.3
                tx8, ty8 = mx8 + int(math.cos(ta8) * 6), my8 + int(math.sin(ta8) * 6)
                pygame.draw.line(surf, WHITE, (tx8, ty8),
                                 (mx8 + int(math.cos(ta8) * 2), my8 + int(math.sin(ta8) * 2)), 1)
            return
        cx, cy = x+self.w//2, y+self.h//2
        pulse = int(3*math.sin(self.anim * 0.1)); r = self.w//2 + pulse
        flash = self.hit_timer > 0 and (self.hit_timer // 3) % 2 == 0
        b_rng = random.Random(12345)  # стабильный рисунок вен/глаз
        if self.kind == 'eye':
            sclera = WHITE if flash else ((205, 205, 215) if self.phase == 1 else (225, 160, 160))
            base = WHITE if flash else ((170, 40, 170) if self.phase==1 else (215, 70, 70))
            # внешнее мясо вокруг склеры
            pygame.draw.circle(surf, base, (cx, cy), r + 6)
            for i in range(10):  # вены на «мясе»
                ang = b_rng.uniform(0, 6.28); rr = r + b_rng.randint(0, 5)
                vx2, vy2 = cx + int(math.cos(ang)*rr), cy + int(math.sin(ang)*rr)
                pygame.draw.line(surf, (140, 20, 140) if self.phase == 1 else (160, 30, 30),
                                 (vx2, vy2), (cx + int(math.cos(ang)*(r-6)), cy + int(math.sin(ang)*(r-6))), 2)
            pygame.draw.circle(surf, sclera, (cx, cy), r)
            # вены на склере
            for i in range(6):
                ang = b_rng.uniform(0, 6.28)
                pygame.draw.line(surf, (230, 90, 90) if flash else (210, 110, 120),
                                 (cx + int(math.cos(ang)*(r-2)), cy + int(math.sin(ang)*(r-2))),
                                 (cx + int(math.cos(ang)*(r*0.55)), cy + int(math.sin(ang)*(r*0.55))), 1)
            # радужка со зрачком, следящим за движением
            look = max(-1.0, min(1.0, self.vx / 4.0))
            ir = r // 3
            ix = cx + int(look * r * 0.18)
            iris = (140, 60, 150) if self.phase == 1 else (170, 40, 40)
            pygame.draw.circle(surf, iris, (ix, cy), ir)
            pygame.draw.circle(surf, lighten(iris, 50), (ix - ir//3, cy - ir//3), ir//3)
            pygame.draw.circle(surf, (15, 10, 15), (ix, cy), max(2, ir//2))
            pygame.draw.circle(surf, WHITE, (ix - ir//4, cy - ir//4), max(1, ir//5))  # блик
        elif self.kind == 'skeletron':
            base = WHITE if flash else (205, 205, 185)
            dark = (25, 18, 18)
            glow = (255, 120, 40) if self.phase == 2 else (255, 200, 90)
            bob = int(math.sin(self.anim * 0.08) * 3)  # челюсть «болтается»
            # парящие кости-руки по бокам
            for side in (-1, 1):
                hx = cx + side * (r + 14)
                hy = cy + int(math.sin(self.anim * 0.08) * 8)
                pygame.draw.circle(surf, base, (hx, hy), 10)
                pygame.draw.circle(surf, dark, (hx - 3, hy - 2), 3)
                pygame.draw.circle(surf, dark, (hx + 3, hy - 2), 3)
            # === ЧЕРЕП (как в террарии): купол + скулы + челюсть, не круг ===
            dome_h = int(r * 1.3)
            dome_y = cy - r - 4
            pygame.draw.ellipse(surf, base, (cx - r, dome_y, r * 2, dome_h))          # черепная коробка
            pygame.draw.ellipse(surf, base, (cx - int(r*0.82), dome_y + int(dome_h*0.45),
                                             int(r*1.64), int(r*0.9)))                # скулы/средняя часть
            # тёмный зазор между черепом и челюстью
            gap_y = dome_y + dome_h + int(r * 0.28)
            pygame.draw.rect(surf, dark, (cx - int(r*0.66), gap_y - 5, int(r*1.32), 8))
            # челюсть — уже черепа, слегка смещается
            jaw_y = gap_y + 4 + bob
            jaw_w = int(r * 1.36); jaw_h = int(r * 0.42)
            pygame.draw.rect(surf, base, (cx - jaw_w//2, jaw_y, jaw_w, jaw_h), border_radius=6)
            # зубы: верхний ряд на черепе и нижний на челюсти, с разделителями
            tooth_n = 8
            for i in range(tooth_n):
                tw = jaw_w // tooth_n
                tx2 = cx - jaw_w//2 + i * tw
                pygame.draw.rect(surf, (235, 235, 220), (tx2 + 1, gap_y - 2, tw - 2, 7), border_radius=2)
                pygame.draw.line(surf, (150, 150, 135), (tx2 + 1, jaw_y), (tx2 + 1, jaw_y + jaw_h), 1)
            pygame.draw.line(surf, (150, 150, 135), (cx - jaw_w//2, jaw_y + jaw_h//2), (cx + jaw_w//2, jaw_y + jaw_h//2), 1)
            # глазницы — большие круглые впадины со светящимися зрачками
            for exo in (-1, 1):
                ecx = cx + exo * int(r * 0.42)
                ecy = dome_y + int(dome_h * 0.55)
                pygame.draw.circle(surf, dark, (ecx, ecy), int(r * 0.30))
                px2 = ecx + max(-4, min(4, int((self.vx / 4.0) * 4)))
                pygame.draw.circle(surf, glow, (px2, ecy), int(r * 0.11))
                pygame.draw.circle(surf, lighten(glow, 60), (px2 - 2, ecy - 2), max(1, int(r * 0.04)))
            # носовая впадина — перевёрнутый треугольник
            nose_y = dome_y + int(dome_h * 0.78)
            pygame.draw.polygon(surf, dark, [(cx, nose_y + 10), (cx - 6, nose_y), (cx + 6, nose_y)])
            # трещины на куполе
            b_rng2 = random.Random(777)
            for _ in range(3):
                sx2 = cx + b_rng2.randint(-r//2, r//2); sy2 = dome_y + 4
                for i in range(4):
                    pygame.draw.line(surf, (150, 150, 135), (sx2, sy2), (sx2 + b_rng2.randint(-3, 3), sy2 + 6), 1)
                    sy2 += 6
        elif self.kind == 'slime_king':
            base = WHITE if flash else (90, 190, 250)
            # тело с градиентом и пузырями
            pygame.draw.ellipse(surf, (55, 140, 210), (x, y+22, self.w, self.h-20))
            pygame.draw.ellipse(surf, base, (x+3, y+20, self.w-6, self.h-26))
            pygame.draw.ellipse(surf, (170, 225, 255), (x+10, y+26, self.w//2-6, self.h//3))
            b_rng3 = random.Random(999)
            for _ in range(5):  # пузыри внутри
                bx2 = x + b_rng3.randint(12, self.w-12); by2 = y + b_rng3.randint(self.h//2, self.h-16)
                pygame.draw.circle(surf, (200, 235, 255), (bx2, by2), b_rng3.randint(2, 4), 1)
            # глаза со зрачками
            look = max(-1.0, min(1.0, self.vx / 4.0))
            for ex in (cx-22, cx+22):
                pygame.draw.circle(surf, WHITE, (ex, cy+2), 16)
                pygame.draw.circle(surf, (20, 25, 30), (ex + int(look*5), cy+2), 8)
                pygame.draw.circle(surf, WHITE, (ex + int(look*5) - 3, cy-3), 3)
            pygame.draw.arc(surf, (55, 140, 210), (cx-10, cy+14, 20, 12), 3.5, 5.9, 2)  # улыбка
            # золотая корона с самоцветами
            crown_y = y + 10
            pygame.draw.polygon(surf, (235, 195, 60),
                                [(cx-24, crown_y+16), (cx-24, crown_y), (cx-16, crown_y+8), (cx-8, crown_y-2),
                                 (cx, crown_y+8), (cx+8, crown_y-2), (cx+16, crown_y+8), (cx+24, crown_y),
                                 (cx+24, crown_y+16)])
            pygame.draw.rect(surf, (190, 150, 40), (cx-24, crown_y+12, 48, 5))
            for gx, gc in ((cx-16, (230, 60, 60)), (cx, (60, 120, 240)), (cx+16, (60, 200, 90))):
                pygame.draw.circle(surf, gc, (gx, crown_y+14), 2)
        else:  # Стена Плоти
            base = WHITE if flash else (150, 30, 50)
            pygame.draw.rect(surf, (100, 18, 34), (x, y, self.w, self.h))
            b_rng4 = random.Random(4242)
            # пульсирующие пятна плоти
            for _ in range(14):
                fx2 = x + b_rng4.randint(6, self.w-14); fy2 = y + b_rng4.randint(6, self.h-14)
                rr2 = b_rng4.randint(6, 13)
                pygame.draw.circle(surf, lighten(base, b_rng4.randint(-15, 25)), (fx2, fy2), rr2)
            # вены
            for _ in range(8):
                vx2 = x + b_rng4.randint(4, self.w-8); vy2 = y + b_rng4.randint(4, self.h-8)
                for i in range(5):
                    pygame.draw.line(surf, (95, 12, 28), (vx2, vy2), (vx2 + b_rng4.randint(-8, 8), vy2 + b_rng4.randint(-8, 8)), 2)
                    vx2 += b_rng4.randint(-8, 8); vy2 += b_rng4.randint(-8, 8)
            # глаза и рты
            for _ in range(5):
                ex2 = x + b_rng4.randint(10, self.w-20); ey2 = y + b_rng4.randint(10, self.h-20)
                pygame.draw.ellipse(surf, (240, 235, 220), (ex2, ey2, 12, 8))
                pygame.draw.circle(surf, (190, 40, 40), (ex2+6, ey2+4), 3)
            for _ in range(3):
                mx2 = x + b_rng4.randint(10, self.w-24); my2 = y + b_rng4.randint(10, self.h-16)
                pygame.draw.ellipse(surf, (60, 8, 14), (mx2, my2, 16, 7))
                for i in range(4):
                    pygame.draw.line(surf, (230, 225, 210), (mx2+2+i*4, my2+1), (mx2+2+i*4, my2+6), 1)

_NPC_NAME_FONT = None
def npc_name_font():
    """Кэш шрифта имён NPC — SysFont на каждый кадр стоил ~30% времени."""
    global _NPC_NAME_FONT
    if _NPC_NAME_FONT is None:
        _NPC_NAME_FONT = pygame.font.SysFont(None, 16)
    return _NPC_NAME_FONT

class NPC:
    def __init__(self, x, y, kind='guide'):
        self.x, self.y = x, y; self.kind = kind; self.w, self.h = 22, 66
        self.vx, self.vy = 0, 0; self.on_ground = False
        self.dir = random.choice((-1, 1)); self.anim = random.randint(0, 60)
        self.idle_timer = random.randint(30, 180)
        if kind == 'guide': self.color = (100, 190, 100); self.name = 'Гайд'
        elif kind == 'merchant': self.color = (200, 175, 80); self.name = 'Торговец'
        else: self.color = (255, 175, 195); self.name = 'Медсестра'

    # ---- физика (как у игрока: не проходит сквозь блоки) ----
    def _solid_at(self, world, tx, ty):
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H: return BLOCKS[world[tx][ty]]['solid']
        return True
    def _collide_x(self, world):
        if self.vx == 0: return
        tx1, tx2, ty1, ty2 = (int(self.x // TILE), int((self.x + self.w - 1) // TILE),
                              int(self.y // TILE), int((self.y + self.h - 1) // TILE))
        if self.vx > 0:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx2, ty): self.x = tx2*TILE - self.w; self.vx = 0; return
        else:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx1, ty): self.x = (tx1+1)*TILE; self.vx = 0; return
    def _collide_y(self, world):
        tx1, tx2, ty1, ty2 = (int(self.x // TILE), int((self.x + self.w - 1) // TILE),
                              int(self.y // TILE), int((self.y + self.h - 1) // TILE))
        if self.vy > 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2): self.y = ty2*TILE - self.h; self.on_ground = True; self.vy = 0; return
        elif self.vy < 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty1): self.y = (ty1+1)*TILE; self.vy = 0; return

    def update(self, world):
        """Спокойное блуждание: ходит, у стен и обрывов разворачивается, иногда стоит."""
        self.anim += 1
        # паузы «постоять»
        if self.idle_timer > 0:
            self.idle_timer -= 1
        elif random.random() < 0.0025:
            self.idle_timer = random.randint(50, 130)
        speed = 0.7
        self.vx = 0 if self.idle_timer > 0 else self.dir * speed
        # разворот у стены/обрыва (только стоя на земле)
        if self.on_ground and self.vx != 0:
            ax = (self.x + self.w + 2) if self.dir > 0 else (self.x - 2)
            atx, fty = int(ax // TILE), int((self.y + self.h + 4) // TILE)
            body_ty1, body_ty2 = int(self.y // TILE), int((self.y + self.h - 1) // TILE)
            wall_ahead = self._solid_at(world, atx, body_ty1) or self._solid_at(world, atx, body_ty2)
            no_floor = not self._solid_at(world, atx, fty)
            if wall_ahead or no_floor:
                self.dir = -self.dir
                self.vx = self.dir * speed
        # гравитация + коллизии
        self.vy += 0.6
        if self.vy > 16: self.vy = 16
        self.x += self.vx
        self._collide_x(world)
        if self.vx == 0 and self.vy == 0:  # упёрся в стену — развернись
            self.dir = -self.dir
        self.y += self.vy; self.on_ground = False; self._collide_y(world)
        if not self.on_ground and self.vy >= 0:  # проба опоры (как у игрока)
            tx1, tx2, _, ty2 = (int(self.x // TILE), int((self.x + self.w - 1) // TILE),
                                int(self.y // TILE), int((self.y + self.h - 1) // TILE))
            feet = self.y + self.h
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2 + 1) and feet >= (ty2 + 1) * TILE - 1.5:
                    self.on_ground = True; self.vy = 0
                    self.y = (ty2 + 1) * TILE - self.h
                    break
        self.x = max(0, min(self.x, WORLD_W * TILE - self.w))
        self.y = min(self.y, WORLD_H * TILE - self.h)

    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        H = self.h
        out = (35, 24, 16)  # тёмный контур
        # тень
        sh = pygame.Surface((self.w + 6, 7), pygame.SRCALPHA)
        pygame.draw.ellipse(sh, (0, 0, 0, 85), (0, 0, self.w + 6, 7))
        surf.blit(sh, (x - 3, y + H - 3))
        skin = (255, 222, 186); skin_d = (200, 168, 135)
        walking = abs(self.vx) > 0.05 and self.on_ground
        if walking:
            ph = math.sin(self.anim * 0.18)
            off_a = -int(max(0.0, ph) * 3); off_b = -int(max(0.0, -ph) * 3)
            arm_swing = int(ph * 2)
        else:
            off_a = off_b = arm_swing = 0
        # террария-пропорции: большая голова, компактное тело
        head_cy = y + 11; head_r = 9
        tor_y = y + 21; tor_h = 18
        leg_y = y + 39; leg_len = 21
        boot_h = 6
        arm_sh = y + 24; arm_len = 14
        pants = (70, 62, 80); boot = (50, 45, 58)
        if self.kind == 'merchant': pants = (95, 70, 45); boot = (60, 42, 26)
        # ноги: шаг только вверх, ботинки упираются в низ хитбокса
        for lx, off, shade in ((x + self.w - 9, off_b, 30), (x + 3, off_a, 0)):
            ly = leg_y + off
            col_l = darken(pants, shade)
            pygame.draw.rect(surf, col_l, (lx, ly, 6, leg_len))
            pygame.draw.rect(surf, out, (lx, ly, 6, leg_len), 1)
            pygame.draw.line(surf, darken(pants, 45 + shade), (lx, ly + 11), (lx + 5, ly + 11), 1)
            pygame.draw.rect(surf, darken(boot, shade), (lx - 1, ly + leg_len, 8, boot_h))
            pygame.draw.rect(surf, out, (lx - 1, ly + leg_len, 8, boot_h), 1)
            pygame.draw.line(surf, darken(boot, 50 + shade), (lx, ly + leg_len + boot_h - 1),
                             (lx + 7, ly + leg_len + boot_h - 1), 1)
        # юбка-халат медсестры поверх ног
        if self.kind == 'nurse':
            pygame.draw.polygon(surf, (240, 240, 246), [
                (x + 1, leg_y - 2), (x + self.w - 1, leg_y - 2),
                (x + self.w + 1, leg_y + 9), (x - 1, leg_y + 9)])
            pygame.draw.polygon(surf, out, [
                (x + 1, leg_y - 2), (x + self.w - 1, leg_y - 2),
                (x + self.w + 1, leg_y + 9), (x - 1, leg_y + 9)], 1)
        # рюкзак за спиной у торговца
        if self.kind == 'merchant':
            bpx = (x - 6) if self.dir > 0 else (x + self.w - 1)
            pygame.draw.rect(surf, (105, 68, 38), (bpx, tor_y + 3, 7, 13))
            pygame.draw.rect(surf, out, (bpx, tor_y + 3, 7, 13), 1)
            pygame.draw.rect(surf, (150, 105, 55), (bpx + 1, tor_y + 8, 5, 2))
        # рубашка с воротником, пуговицами и ремнём
        cd = darken(self.color, 35)
        pygame.draw.rect(surf, cd, (x + self.w - 6, tor_y, 4, tor_h))
        pygame.draw.rect(surf, self.color, (x + 2, tor_y, self.w - 4, tor_h))
        pygame.draw.rect(surf, out, (x + 2, tor_y, self.w - 4, tor_h), 1)
        pygame.draw.line(surf, lighten(self.color, 45), (x + 3, tor_y + 2), (x + self.w - 3, tor_y + 2), 1)
        pygame.draw.rect(surf, lighten(self.color, 20), (x + 2, tor_y, 2, tor_h))
        for i in range(2):
            pygame.draw.circle(surf, (60, 45, 25), (x + self.w // 2, tor_y + 5 + i * 6), 1)
        pygame.draw.rect(surf, (80, 58, 30), (x + 2, tor_y + tor_h - 3, self.w - 4, 3))
        pygame.draw.rect(surf, out, (x + 2, tor_y + tor_h - 3, self.w - 4, 3), 1)
        pygame.draw.rect(surf, (190, 170, 60), (x + self.w // 2 - 1, tor_y + tor_h - 3, 3, 3))
        pygame.draw.rect(surf, skin, (x + self.w // 2 - 2, tor_y - 5, 4, 6))  # шея
        # фартук и крест медсестры, мешочек монет торговца
        if self.kind == 'nurse':
            pygame.draw.rect(surf, (250, 250, 253), (x + 4, tor_y + 6, self.w - 8, tor_h - 6))
            pygame.draw.rect(surf, out, (x + 4, tor_y + 6, self.w - 8, tor_h - 6), 1)
            pygame.draw.rect(surf, (220, 60, 60), (x + self.w // 2 - 1, tor_y + 8, 2, 5))
            pygame.draw.rect(surf, (220, 60, 60), (x + self.w // 2 - 2, tor_y + 9, 4, 2))
        elif self.kind == 'merchant':
            pygame.draw.rect(surf, (140, 95, 50), (x + 3, tor_y + 7, 5, 6))
            pygame.draw.rect(surf, out, (x + 3, tor_y + 7, 5, 6), 1)
            pygame.draw.circle(surf, (230, 200, 80), (x + 5, tor_y + 10), 1)
        # руки в противофазе с кистями
        pygame.draw.rect(surf, darken(self.color, 25), (x - 2, arm_sh + arm_swing, 4, arm_len))
        pygame.draw.rect(surf, out, (x - 2, arm_sh + arm_swing, 4, arm_len), 1)
        pygame.draw.circle(surf, skin_d, (x, arm_sh + arm_swing + arm_len), 2)
        pygame.draw.rect(surf, darken(self.color, 25), (x + self.w - 2, arm_sh - arm_swing, 4, arm_len))
        pygame.draw.rect(surf, out, (x + self.w - 2, arm_sh - arm_swing, 4, arm_len), 1)
        pygame.draw.circle(surf, skin, (x + self.w, arm_sh - arm_swing + arm_len), 2)
        # БОЛЬШАЯ голова с контуром
        hx, hy = x + self.w // 2, head_cy
        blink = (self.anim % 220) < 9
        if self.kind == 'guide':  # хвост сзади
            ptx = hx - self.dir * (head_r + 1)
            pygame.draw.ellipse(surf, (90, 62, 38), (ptx - 3, hy - 6, 6, 14))
        pygame.draw.circle(surf, (90, 62, 38), (hx, hy), head_r + 1)
        pygame.draw.circle(surf, out, (hx, hy), head_r + 1, 1)
        pygame.draw.circle(surf, skin, (hx, hy + 2), head_r - 1)
        pygame.draw.rect(surf, skin, (hx - head_r + 1, hy, head_r * 2 - 2, 6))
        pygame.draw.arc(surf, (170, 110, 90), (hx - 3, hy + 3, 6, 6), 3.5, 5.9, 1)
        e_off = 1 if self.dir > 0 else -1
        if blink:
            pygame.draw.line(surf, out, (hx - 5 + e_off, hy + 1), (hx - 1 + e_off, hy + 1), 1)
            pygame.draw.line(surf, out, (hx + 2 + e_off, hy + 1), (hx + 6 + e_off, hy + 1), 1)
        else:
            pygame.draw.circle(surf, WHITE, (hx - 3 + e_off, hy + 1), 2)
            pygame.draw.circle(surf, WHITE, (hx + 3 + e_off, hy + 1), 2)
            pygame.draw.circle(surf, (35, 35, 45), (hx - 3 + e_off * 2, hy + 1), 1)
            pygame.draw.circle(surf, (35, 35, 45), (hx + 3 + e_off * 2, hy + 1), 1)
        pygame.draw.circle(surf, (255, 150, 150), (hx - 6, hy + 3), 1)
        pygame.draw.circle(surf, (255, 150, 150), (hx + 6, hy + 3), 1)
        # брови и борода у торговца
        if self.kind == 'merchant':
            pygame.draw.line(surf, (70, 50, 30), (hx - 5 + e_off, hy - 3), (hx - 1 + e_off, hy - 3), 1)
            pygame.draw.line(surf, (70, 50, 30), (hx + 2 + e_off, hy - 3), (hx + 5 + e_off, hy - 3), 1)
            pygame.draw.arc(surf, (205, 205, 210), (hx - 4, hy + 2, 8, 7), 3.5, 6.0, 2)
        # волосы / шапка по профессии
        if self.kind == 'guide':
            pygame.draw.ellipse(surf, (90, 62, 38), (hx - head_r, hy - head_r - 2, head_r * 2, 9))
            pygame.draw.rect(surf, (90, 62, 38), (hx - head_r, hy - 4, 4, 8))
            pygame.draw.rect(surf, (90, 62, 38), (hx + head_r - 4, hy - 4, 4, 8))
            pygame.draw.line(surf, (70, 44, 24), (hx - head_r + 2, hy - 2), (hx + 3, hy - 2), 1)
            pygame.draw.arc(surf, (140, 100, 60), (hx - head_r, hy - head_r - 2, head_r * 2, 9), 3.0, 4.4, 1)
        elif self.kind == 'merchant':
            pygame.draw.ellipse(surf, (85, 58, 30), (hx - head_r - 2, hy - 6, head_r * 2 + 4, 5))
            pygame.draw.rect(surf, (105, 72, 38), (hx - 6, hy - 16, 12, 11))
            pygame.draw.rect(surf, out, (hx - 6, hy - 16, 12, 11), 1)
            pygame.draw.rect(surf, (200, 170, 70), (hx - 6, hy - 8, 12, 2))
        else:  # медсестра: белый чепец с крестом
            pygame.draw.ellipse(surf, (245, 245, 250), (hx - head_r, hy - head_r - 2, head_r * 2, 9))
            pygame.draw.rect(surf, (225, 225, 232), (hx - head_r, hy - 4, 4, 8))
            pygame.draw.rect(surf, (225, 225, 232), (hx + head_r - 4, hy - 4, 4, 8))
            pygame.draw.rect(surf, (220, 60, 60), (hx - 1, hy - 10, 2, 5))
            pygame.draw.rect(surf, (220, 60, 60), (hx - 2, hy - 9, 4, 2))
        f = npc_name_font().render(self.name, True, WHITE)
        surf.blit(f, (x + self.w // 2 - f.get_width() // 2, y - 22))

class Critter:
    """Дневная фауна: птицы, бабочки и ночные светлячки. Оживляет мир, как кролики/птицы в Террарии."""
    def __init__(self, kind, x, y):
        self.kind = kind; self.x = x; self.y = y
        self.vx, self.vy = 0, 0
        self.anim = random.randint(0, 100)
        self.state = 'fly'          # bird: sit/fly
        self.sit_timer = random.randint(60, 300)
        self.dir = random.choice((-1, 1))
        self.base_y = y
        self.hue = random.choice(((255, 120, 110), (110, 170, 255), (255, 205, 90), (200, 140, 255)))
    def update(self, world, player):
        self.anim += 1
        px, py = player.x + player.w / 2, player.y + player.h / 2
        if self.kind == 'bird':
            dist = math.hypot(px - self.x, py - self.y)
            if self.state == 'sit':
                self.sit_timer -= 1
                self.vx = self.vy = 0
                if self.sit_timer <= 0 or dist < 70:   # взлетает при приближении
                    self.state = 'fly'; self.dir = -1 if px < self.x else 1
            else:
                self.vx = self.dir * 1.1
                self.vy = math.sin(self.anim * 0.11) * 0.55
                if random.random() < 0.006 and dist > 160:  # иногда садится
                    self.state = 'sit'; self.sit_timer = random.randint(120, 400)
        elif self.kind == 'butterfly':
            self.vx = self.dir * 0.5
            self.vy = math.sin(self.anim * 0.2) * 0.7
            if random.random() < 0.01: self.dir = -self.dir
        else:  # firefly — неторопливое парение с мерцанием
            self.vx = math.sin(self.anim * 0.05 + self.base_y) * 0.4
            self.vy = math.cos(self.anim * 0.04) * 0.3
        self.x += self.vx; self.y += self.vy
        if self.kind == 'bird' and self.state == 'sit':
            # опора под лапками
            ty = int((self.y + 4) // TILE); tx = int(self.x // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H and not BLOCKS[world[tx][ty]]['solid']:
                self.state = 'fly'
    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        if self.kind == 'bird':
            flap = int(abs(math.sin(self.anim * 0.35)) * 3) if self.state == 'fly' else 0
            body_c = self.hue
            pygame.draw.ellipse(surf, body_c, (x - 5, y - 3, 10, 6))
            pygame.draw.circle(surf, body_c, (x + self.dir * 4, y - 4), 3)
            pygame.draw.circle(surf, out_c := (30, 22, 15), (x + self.dir * 5, y - 5), 1)  # глаз
            pygame.draw.polygon(surf, (255, 150, 60), [(x + self.dir * 6, y - 4), (x + self.dir * 9, y - 3), (x + self.dir * 6, y - 2)])  # клюв
            pygame.draw.polygon(surf, darken(body_c, 35), [(x - 1, y - 2 - flap), (x - 8, y - 6 - flap), (x - 3, y)])
            pygame.draw.polygon(surf, darken(body_c, 20), [(x + 1, y - 2 - flap), (x + 8, y - 6 - flap), (x + 3, y)])
            pygame.draw.line(surf, (70, 50, 30), (x - 2, y + 3), (x - 2, y + 4), 1)
            pygame.draw.line(surf, (70, 50, 30), (x + 2, y + 3), (x + 2, y + 4), 1)
        elif self.kind == 'butterfly':
            flap = int(abs(math.sin(self.anim * 0.45)) * 3)
            pygame.draw.ellipse(surf, (40, 34, 30), (x - 1, y - 2, 2, 5))
            for sgn in (-1, 1):
                ww = 4 - flap // 2 if sgn == self.dir else 4 - flap // 2
                pygame.draw.ellipse(surf, self.hue, (x + sgn * 1 - (2 if sgn < 0 else 0), y - 3, max(2, ww), 4))
                pygame.draw.ellipse(surf, lighten(self.hue, 40), (x + sgn * 1, y - 2, max(1, ww - 2), 2))
        else:  # светлячок
            tw = 0.5 + 0.5 * math.sin(self.anim * 0.15)
            a = int(90 + 150 * tw)
            s = pygame.Surface((8, 8), pygame.SRCALPHA)
            pygame.draw.circle(s, (200, 255, 120, a // 3), (4, 4), 4)
            pygame.draw.circle(s, (230, 255, 150, a), (4, 4), 2)
            surf.blit(s, (x - 4, y - 4))

class Pet:
    def __init__(self, player):
        self.x, self.y = player.x, player.y; self.vx, self.vy = 0, 0
        self.w, self.h = 20, 16; self.anim = 0
    def update(self, world, player, enemies):
        self.anim += 1
        dx = (player.x - 40) - self.x; dy = (player.y - 20) - self.y
        self.vx = max(-6, min(6, dx * 0.05)); self.vy = max(-6, min(6, dy * 0.05))
        self.x += self.vx; self.y += self.vy
    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        bounce = int(abs(math.sin(self.anim*0.1)) * 2); y -= bounce
        squash = int(2 * math.sin(self.anim * 0.15))
        # призрачный слизень: полупрозрачное тело с бликом
        body = pygame.Surface((self.w + 8, self.h + 6), pygame.SRCALPHA)
        pygame.draw.ellipse(body, (100, 200, 255, 60), (0, 2, self.w + 8, self.h + 2))
        pygame.draw.ellipse(body, (140, 220, 255, 110), (3, 0, self.w + 2, self.h - 1))
        surf.blit(body, (x - 4, y - 2))
        # глаза и ушки-антенки
        pygame.draw.circle(surf, WHITE, (x+6, y+7), 3)
        pygame.draw.circle(surf, WHITE, (x+self.w-6, y+7), 3)
        pygame.draw.circle(surf, (25, 40, 60), (x+6, y+7), 1)
        pygame.draw.circle(surf, (25, 40, 60), (x+self.w-6, y+7), 1)
        pygame.draw.line(surf, (140, 220, 255), (x+6, y), (x+4, y-3-squash), 1)
        pygame.draw.line(surf, (140, 220, 255), (x+self.w-6, y), (x+self.w-4, y-3-squash), 1)

class Player:
    def __init__(self):
        self.x = WORLD_W * TILE // 2; self.y = 0
        self.w, self.h = 22, 70  # ~3 блока ростом, как персонаж в Террарии
        self.vx, self.vy = 0, 0
        self.on_ground = False; self.hp = self.maxhp = 100
        self.mana = self.max_mana = 50; self.invuln = 0
        self.xp = 0; self.level = 1; self.xp_to_next = 100
        self.buffs = {}; self.extra_jumps = 0
        self.anim = 0; self.facing = 1; self.attack_anim = 0
        self.attack_anim_max = 24
        self.attack_angle = 0.0  # направление удара (к курсору)
        self.land_timer = 0
        self.respawn_x = WORLD_W * TILE // 2; self.respawn_y = 0
    def rect(self): return pygame.Rect(self.x, self.y, self.w, self.h)
    def take_damage(self, dmg):
        if self.invuln > 0: return
        # креатив: урона нет (враги, падение, лава, снаряды — всё через эту точку)
        if GAME is not None and getattr(GAME, 'mode', 'survival') == 'creative':
            return
        red = sum(ITEMS[inv.armor[p]].get('def', 0) for p in ('helm','chest','legs') if inv.armor[p])
        if has_acc_effect('shield'): red += 6  # Клык плоти
        dmg = max(1, dmg - red); self.hp -= dmg; self.invuln = 120; self.vy = -5
        sounds.play('hurt'); add_float(self.x, self.y-20, f"-{dmg}", RED)
        attacker = getattr(GAME, 'pending_pvp_attacker', None) if GAME else None
        if GAME is not None: GAME.pending_pvp_attacker = None
        if self.hp <= 0:
            self.hp = self.maxhp
            self.x = self.respawn_x; self.y = self.respawn_y; self.vx = self.vy = 0
            set_msg("Вы погибли!")
            if GAME is not None:
                GAME.unlock('death')
                if attacker is not None:
                    GAME._register_frag(attacker)
    def heal(self, amt):
        self.hp = min(self.maxhp, self.hp + amt); add_float(self.x, self.y-30, f"+{amt}", GREEN)
    def add_xp(self, amt):
        self.xp += amt
        while self.xp >= self.xp_to_next:
            self.xp -= self.xp_to_next; self.level += 1; self.xp_to_next = int(100 * self.level * 1.3)
            self.maxhp += 10; self.max_mana += 10; self.hp = self.maxhp; self.mana = self.max_mana
            sounds.play('levelup'); add_float(self.x, self.y-40, f"LVL {self.level}!", YELLOW)
    def _tiles_overlapping(self):
        return (int(self.x // TILE), int((self.x + self.w - 1) // TILE),
                int(self.y // TILE), int((self.y + self.h - 1) // TILE))
    def _solid_at(self, world, tx, ty):
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H: return BLOCKS[world[tx][ty]]['solid']
        if ty >= WORLD_H and 0 <= tx < WORLD_W: return False  # под миром бездна — можно провалиться
        return True
    def _collide_x(self, world):
        if self.vx == 0: return
        tx1, tx2, ty1, ty2 = self._tiles_overlapping()
        if self.vx > 0:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx2, ty): self.x = tx2*TILE - self.w; self.vx = 0; return
        else:
            for ty in range(ty1, ty2+1):
                if self._solid_at(world, tx1, ty): self.x = (tx1+1)*TILE; self.vx = 0; return
    def _collide_y(self, world):
        tx1, tx2, ty1, ty2 = self._tiles_overlapping()
        if self.vy > 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2): self.y = ty2*TILE - self.h; self.on_ground = True; self.vy = 0; return
        elif self.vy < 0:
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty1): self.y = (ty1+1)*TILE; self.vy = 0; return
        else:
            # стоим ровно на опоре: тайл сразу под ногами — держим on_ground
            for tx in range(tx1, tx2+1):
                if self._solid_at(world, tx, ty2 + 1) and abs((ty2 + 1) * TILE - (self.y + self.h)) < 1.5:
                    self.on_ground = True
                    break
    def _ice_under(self, world):
        if not self.on_ground: return False
        tx1, tx2, _, ty2 = self._tiles_overlapping()
        tyu = ty2 + 1
        if tyu >= WORLD_H: return False
        for txg in range(tx1, tx2 + 1):
            if 0 <= txg < WORLD_W and world[txg][tyu] == ICE: return True
        return False

    def update(self, world):
        keys = pygame.key.get_pressed()
        speed = MOVE_SPEED
        _, set_bonus = inv.get_set_bonus()
        if set_bonus and 'speed' in set_bonus: speed *= set_bonus['speed']
        if 'speed' in self.buffs: speed *= 1.5
        if HERMES_BOOTS in inv.accessories: speed *= 1.4
        move = 0
        kL = settings.key('left'); kR = settings.key('right')
        if kL is not None and keys[kL]: move -= 1; self.facing = -1
        if kR is not None and keys[kR]: move += 1; self.facing = 1
        target_vx = move * speed
        if self.on_ground and self._ice_under(world):
            self.vx += (target_vx - self.vx) * 0.07  # лёд: скользим, набираем и гасим скорость плавно
        else:
            self.vx = target_vx
        kJ = settings.key('jump'); jump_pressed = (kJ is not None and keys[kJ])
        jump_power = JUMP_POWER * (1.15 if has_acc_effect('jump') else 1.0)
        has_double = (CLOUD_IN_A_BOTTLE in inv.accessories)
        if jump_pressed and self.on_ground: self.vy = -jump_power; self.on_ground = False
        elif jump_pressed and has_double and self.extra_jumps < 1 and self.vy > -3:
            self.vy = -jump_power * 0.9; self.extra_jumps += 1
        self.vy += GRAVITY
        if self.vy > 16: self.vy = 16
        was_air = not self.on_ground
        self.x += self.vx; self._collide_x(world)
        self.y += self.vy; self.on_ground = False; self._collide_y(world)
        if not self.on_ground and self.vy >= 0:
            # проба опоры: стоим на тайле прямо под ногами (в пределах 1.5px)
            tx1g, tx2g, _, ty2g = self._tiles_overlapping()
            feet = self.y + self.h
            for txg in range(tx1g, tx2g+1):
                if self._solid_at(world, txg, ty2g + 1) and feet >= (ty2g + 1) * TILE - 1.5:
                    self.on_ground = True; self.vy = 0
                    self.y = (ty2g + 1) * TILE - self.h
                    break
        if was_air and self.on_ground:
            self.land_timer = 20
        self.x = max(0, min(self.x, WORLD_W * TILE - self.w)); self.y = max(0, self.y)  # низ открыт в бездну
        if self.on_ground: self.extra_jumps = 0
        if self.invuln > 0: self.invuln -= 1
        if self.attack_anim > 0: self.attack_anim -= 1
        if self.land_timer > 0: self.land_timer -= 1
        mana_regen = 0.15 if MANA_FLOWER in inv.accessories else 0.05
        self.mana = min(self.max_mana, self.mana + mana_regen)
        if has_acc_effect('regen'): self.hp = min(self.maxhp, self.hp + 0.06)  # Талисман взгляда
        if 'regen' in self.buffs: self.hp = min(self.maxhp, self.hp + 0.1)
        for b in list(self.buffs.keys()):
            self.buffs[b] -= 1
            if self.buffs[b] <= 0: del self.buffs[b]
        if abs(self.vx) > 0.1: self.anim += 1

    def draw(self, surf, camx, camy):
        x = int(self.x - camx); y = int(self.y - camy)
        if self.land_timer > 0:
            y += int(2 * self.land_timer / 20)
        cx = x + self.w // 2
        H = self.h
        # террария-пропорции: большая голова (~34% роста), компактное тело, тёмный контур
        head_cy = y + 14; head_r = 10
        tor_y = y + 24; tor_h = 20
        leg_y = y + 44; leg_len = 20          # штаны до y+64
        boot_h = 6                            # ботинки y+64..y+70 — вплотную к низу хитбокса
        arm_sh = y + 27; arm_len = 16
        sh_y = y + 30                         # плечо руки с мечом
        leg_w = 7 if self.w >= 22 else 6

        shadow = pygame.Surface((self.w + 6, 8), pygame.SRCALPHA)
        pygame.draw.ellipse(shadow, (0, 0, 0, 90), (0, 0, self.w + 6, 8))
        surf.blit(shadow, (x - 3, y + self.h - 3))

        flash = self.invuln > 0 and (self.invuln // 4) % 2 == 0
        # плащ за спиной: полощется на бегу, поднимается в прыжке (цвет — под броню)
        cape_col = (150, 45, 45)
        if inv.armor['chest']: cape_col = darken(ITEMS[inv.armor['chest']]['color'], 45)
        cape_sway = int(math.sin(self.anim * 0.22) * (3 if abs(self.vx) > 0.1 else 1))
        cape_bot = tor_y + (14 if not self.on_ground else 24)
        cbx = (x - 4) if self.facing > 0 else (x + self.w - 3)
        pygame.draw.polygon(surf, cape_col, [
            (cbx, tor_y + 1), (cbx + 7, tor_y + 1),
            (cbx + 7 + cape_sway, cape_bot), (cbx + cape_sway - 1, cape_bot + 2)])
        pygame.draw.line(surf, darken(cape_col, 40), (cbx, tor_y + 1),
                         (cbx + cape_sway - 1, cape_bot + 2), 1)
        skin = (255, 255, 255) if flash else (235, 185, 145)
        skin_dark = (255, 255, 255) if flash else (190, 140, 105)
        out = (255, 255, 255) if flash else (35, 24, 16)   # тёмный контур силуэта

        walking = abs(self.vx) > 0.1 and self.on_ground
        airborne = not self.on_ground
        arm_swing = int(math.sin(self.anim * 0.3) * 3) if walking else 0
        # шаг: нога поднимается только ВВЕРХ (никогда не входит в блок), одна всегда на земле
        if walking:
            ph = math.sin(self.anim * 0.3)
            off_a = -int(max(0.0, ph) * 4); off_b = -int(max(0.0, -ph) * 4)
        elif airborne:
            off_a = -3; off_b = -3
        else:
            off_a = 0; off_b = 0

        leg_col = (58, 58, 150)
        if inv.armor['legs']: leg_col = ITEMS[inv.armor['legs']]['color']
        boot_col = (58, 38, 24)
        for lx, off, shade in ((x + self.w - 10, off_b, 30), (x + 3, off_a, 0)):
            ly = leg_y + off
            col_l = darken(leg_col, shade)
            pygame.draw.rect(surf, col_l, (lx, ly, leg_w, leg_len))
            pygame.draw.rect(surf, out, (lx, ly, leg_w, leg_len), 1)
            pygame.draw.rect(surf, darken(boot_col, shade), (lx - 1, ly + leg_len, leg_w + 2, boot_h))
            pygame.draw.rect(surf, out, (lx - 1, ly + leg_len, leg_w + 2, boot_h), 1)
            pygame.draw.line(surf, darken(boot_col, 50 + shade), (lx, ly + leg_len + boot_h - 1),
                             (lx + leg_w + 1, ly + leg_len + boot_h - 1), 1)
            pygame.draw.line(surf, darken(leg_col, 40 + shade), (lx, ly + leg_len // 2),
                             (lx + leg_w - 1, ly + leg_len // 2), 1)

        torso_col = (195, 58, 58)
        if inv.armor['chest']: torso_col = ITEMS[inv.armor['chest']]['color']
        pygame.draw.rect(surf, torso_col, (x + 2, tor_y, self.w - 4, tor_h))
        pygame.draw.rect(surf, out, (x + 2, tor_y, self.w - 4, tor_h), 1)
        pygame.draw.line(surf, lighten(torso_col, 55), (x + 3, tor_y + 2), (x + self.w - 3, tor_y + 2), 1)
        pygame.draw.rect(surf, darken(torso_col, 30), (x + self.w - 6, tor_y + 1, 4, tor_h - 2))
        # наплечники
        pygame.draw.rect(surf, lighten(torso_col, 45), (x + 2, tor_y, 5, 4))
        pygame.draw.rect(surf, lighten(torso_col, 45), (x + self.w - 7, tor_y, 5, 4))
        pygame.draw.rect(surf, (74, 52, 30), (x + 2, tor_y + tor_h - 3, self.w - 4, 3))
        pygame.draw.rect(surf, out, (x + 2, tor_y + tor_h - 3, self.w - 4, 3), 1)
        pygame.draw.rect(surf, (222, 190, 60), (cx - 2, tor_y + tor_h - 3, 4, 3))
        pygame.draw.rect(surf, skin, (cx - 2, head_cy + head_r - 3, 4, 6))  # шея

        arm_col = skin
        if inv.armor['chest']: arm_col = ITEMS[inv.armor['chest']]['color']
        la_x = x - 2
        la_y = arm_sh + arm_swing
        pygame.draw.rect(surf, darken(arm_col, 25), (la_x, la_y, 4, arm_len))
        pygame.draw.rect(surf, out, (la_x, la_y, 4, arm_len), 1)
        pygame.draw.circle(surf, skin_dark, (la_x + 2, la_y + arm_len), 2)
        ra_x = x + self.w - 2
        if self.attack_anim > 0:
            # прогресс удара 0..1
            maxa = max(1, self.attack_anim_max)
            prog = 1.0 - (self.attack_anim / maxa)
            # дуга вокруг направления атаки (к курсору)
            base = self.attack_angle
            # замах: от -90° до +40° относительно направления взгляда/удара
            side = 1 if abs(math.cos(base)) < 0.2 else (1 if math.cos(base) >= 0 else -1)
            if self.facing < 0:
                side = -1
            else:
                side = 1
            # угол клинка: широкий взмах в сторону facing
            swing = -1.2 + prog * 2.4  # радианы дуги
            ang = base + side * swing * (1 if side > 0 else 1)
            # рука
            hand_x = cx + int(math.cos(ang) * 16)
            hand_y = sh_y + int(math.sin(ang) * 14)
            pygame.draw.line(surf, arm_col, (cx + side * 6, sh_y), (hand_x, hand_y), 4)
            pygame.draw.circle(surf, skin, (hand_x, hand_y), 3)
            # клинок
            blade_len = int(H * 0.45)
            tip_x = hand_x + int(math.cos(ang) * blade_len)
            tip_y = hand_y + int(math.sin(ang) * blade_len)
            # толщина клинка — перпендикуляр
            px = -math.sin(ang)
            py = math.cos(ang)
            # цвет меча из выбранного предмета, если есть
            blade_col = (210, 210, 220)
            edge_col = (255, 255, 255)
            try:
                sel = inv.get_selected()
                if sel and ITEMS.get(sel[0], {}).get('type') == 'sword':
                    blade_col = ITEMS[sel[0]].get('color', blade_col)
                    edge_col = lighten(blade_col, 80)
            except Exception:
                pass
            # тело клинка (полигон)
            w1, w2 = 3.2, 1.2
            pts = [
                (hand_x + int(px * w1), hand_y + int(py * w1)),
                (hand_x - int(px * w1), hand_y - int(py * w1)),
                (tip_x - int(px * w2), tip_y - int(py * w2)),
                (tip_x + int(px * w2), tip_y + int(py * w2)),
            ]
            pygame.draw.polygon(surf, blade_col, pts)
            pygame.draw.line(surf, edge_col, (hand_x, hand_y), (tip_x, tip_y), 1)
            # гарда
            gx1 = hand_x + int(px * 6)
            gy1 = hand_y + int(py * 6)
            gx2 = hand_x - int(px * 6)
            gy2 = hand_y - int(py * 6)
            pygame.draw.line(surf, (180, 160, 60), (gx1, gy1), (gx2, gy2), 3)
            # след взмаха в первой половине атаки
            if prog < 0.55:
                trail_ang = base + side * (-1.2 + (prog + 0.15) * 2.4)
                for k in range(3):
                    ta = trail_ang - side * 0.18 * k
                    tx1 = cx + int(math.cos(ta) * 10)
                    ty1 = sh_y + int(math.sin(ta) * 10)
                    tx2 = cx + int(math.cos(ta) * (26 - k * 2))
                    ty2 = sh_y + int(math.sin(ta) * (20 - k))
                    a = 120 - k * 35
                    col = (255, 255, 200)
                    pygame.draw.line(surf, col, (tx1, ty1), (tx2, ty2), 2)
        else:
            ra_y = arm_sh - arm_swing
            pygame.draw.rect(surf, arm_col, (ra_x, ra_y, 4, arm_len))
            pygame.draw.rect(surf, out, (ra_x, ra_y, 4, arm_len), 1)
            pygame.draw.circle(surf, skin, (ra_x + 2, ra_y + arm_len), 2)

        if inv.armor['helm']:
            helm_col = ITEMS[inv.armor['helm']]['color']
            pygame.draw.circle(surf, helm_col, (cx, head_cy), head_r + 1)
            pygame.draw.circle(surf, out, (cx, head_cy), head_r + 1, 1)
            pygame.draw.rect(surf, (15, 15, 30), (cx - 8, head_cy - 2, 16, 7))
            eye_x = cx + self.facing * 1
            pygame.draw.circle(surf, (150, 220, 255), (eye_x - 3, head_cy), 1)
            pygame.draw.circle(surf, (150, 220, 255), (eye_x + 3, head_cy), 1)
            pygame.draw.rect(surf, lighten(helm_col, 30), (cx - 1, head_cy - 13, 2, 5))
            pygame.draw.arc(surf, lighten(helm_col, 70), (cx - 9, head_cy - 9, 18, 12), 2.8, 3.5, 1)
        else:
            # БОЛЬШАЯ голова с тёмным контуром: волосы с чёлкой, глаза с зрачками, румянец
            pygame.draw.circle(surf, (98, 62, 36), (cx, head_cy), head_r + 1)
            pygame.draw.circle(surf, out, (cx, head_cy), head_r + 1, 1)
            pygame.draw.circle(surf, skin, (cx, head_cy + 2), head_r - 1)
            pygame.draw.rect(surf, skin, (cx - head_r + 1, head_cy, head_r * 2 - 2, 7))
            pygame.draw.ellipse(surf, (98, 62, 36), (cx - head_r, head_cy - head_r - 1, head_r * 2, 9))
            pygame.draw.rect(surf, (98, 62, 36), (cx - head_r, head_cy - 4, 4, 8))
            pygame.draw.rect(surf, (98, 62, 36), (cx + head_r - 4, head_cy - 4, 4, 8))
            pygame.draw.line(surf, (70, 44, 24), (cx - head_r + 2, head_cy - 2), (cx + 3, head_cy - 2), 1)
            pygame.draw.arc(surf, (150, 108, 66), (cx - head_r, head_cy - head_r - 1, head_r * 2, 9), 3.0, 4.4, 1)
            eye_y = head_cy + 1
            blink = (self.anim % 230) < 9
            e_off = self.facing * 1
            if blink:
                pygame.draw.line(surf, out, (cx - 5 + e_off, eye_y), (cx - 1 + e_off, eye_y), 1)
                pygame.draw.line(surf, out, (cx + 2 + e_off, eye_y), (cx + 6 + e_off, eye_y), 1)
            else:
                pygame.draw.circle(surf, WHITE, (cx - 3 + e_off, eye_y), 2)
                pygame.draw.circle(surf, WHITE, (cx + 3 + e_off, eye_y), 2)
                pygame.draw.circle(surf, (35, 35, 60), (cx - 3 + e_off * 2, eye_y), 1)
                pygame.draw.circle(surf, (35, 35, 60), (cx + 3 + e_off * 2, eye_y), 1)
            pygame.draw.line(surf, skin_dark, (cx - 2, head_cy + 6), (cx + 2, head_cy + 6), 1)
            pygame.draw.circle(surf, (245, 160, 150), (cx - 6, head_cy + 3), 1)
            pygame.draw.circle(surf, (245, 160, 150), (cx + 6, head_cy + 3), 1)

class FloatText:
    def __init__(self, x, y, text, color):
        self.x, self.y = x, y; self.text = text; self.color = color; self.life = 120
    def update(self): self.y -= 1.4; self.life -= 1
    def draw(self, surf, camx, camy, font):
        if self.life > 0:
            f = font.render(self.text, True, self.color)
            a = min(255, self.life * 4)
            s = pygame.Surface((f.get_width(), f.get_height()), pygame.SRCALPHA)
            s.blit(f, (0,0)); s.set_alpha(a)
            surf.blit(s, (self.x-camx-f.get_width()//2, self.y-camy))

# ==================== СЕТЬ (LAN-мультиплеер) ====================
class WorldDrop:
    _next_id = 1
    def __init__(self, x, y, iid, cnt=1, did=None):
        self.x, self.y = x, y
        self.iid, self.cnt = iid, cnt
        if did is None:
            self.id = WorldDrop._next_id
            WorldDrop._next_id += 1
        else:
            self.id = did
        self.vy = -2
        self.life = 60 * 30  # 30 сек при 60fps-экв, тикаем каждый кадр

    def update(self):
        self.life -= 1
        self.vy = min(8, self.vy + 0.3)
        self.y += self.vy

    def draw(self, surf, camx, camy):
        draw_item_icon(surf, self.iid, int(self.x - camx) - 8, int(self.y - camy) - 8, 16)

class NetworkManager:
    """TCP-хост/клиент: мир, игроки, враги, лут, чат, пинг, реконнект."""
    def __init__(self, game):
        self.game = game
        self.mode = None  # 'host' | 'client' | None
        self.sock = None
        self.conn = None
        self.addr = None
        self.running = False
        self.thread = None
        self.lock = threading.Lock()
        self.inbox = deque()
        self.remote = None
        self.connected = False
        self.status = ''
        self.my_id = 0
        self.nickname = 'Игрок'
        self.remote_nick = 'Игрок'
        self.ping_ms = 0
        self._ping_sent_at = 0
        self.last_host_ip = '127.0.0.1'
        self.was_client = False  # для кнопки реконнекта
        self.port = NET_PORT
        self.connect_timeout = 20.0  # для интернета
        self.clients = {}   # хост: id -> {'sock','addr','nick','x','y','hp','pvp','kills','ping','alive'}
        self.players = {}   # клиент: id -> {'nick','x','y','hp','pvp','kills','ping','host'}
        self.next_id = 2

    def _send(self, sock, obj):
        try:
            raw = zlib.compress(json.dumps(obj, separators=(',', ':')).encode('utf-8'), 6)
            sock.sendall(NET_HEADER.pack(len(raw)) + raw)
            return True
        except Exception:
            return False

    def _recv_exact(self, sock, n):
        buf = b''
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _recv(self, sock):
        hdr = self._recv_exact(sock, 4)
        if not hdr:
            return None
        (length,) = NET_HEADER.unpack(hdr)
        if length <= 0 or length > 50_000_000:
            return None
        data = self._recv_exact(sock, length)
        if not data:
            return None
        try:
            return json.loads(zlib.decompress(data).decode('utf-8'))
        except Exception:
            return None

    def start_host(self, port=None):
        self.stop(keep_nick=True)
        self.mode = 'host'
        self.my_id = 1
        self.was_client = False
        if port:
            self.port = int(port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        try:
            self.sock.bind(('0.0.0.0', self.port))
            self.sock.listen(1)
            self.sock.settimeout(1.0)
            self.running = True
            radmin = _get_radmin_ip()
            if radmin:
                self.status = f'Radmin OK · дайте другу IP: {radmin}:{self.port}'
            else:
                local = ', '.join(_get_local_ips()[:2])
                self.status = f'Хост :{self.port} | IP: {local} (включите Radmin VPN!)'
            self.thread = threading.Thread(target=self._host_loop, daemon=True)
            self.thread.start()
            # маяк: объявляем сервер в локальной сети для браузера серверов
            _beacon_tx.start(self.port, self.nickname, getattr(self.game, 'world_size', ''))
            return True
        except Exception as e:
            self.status = f'Ошибка хоста: {e}'
            self.mode = None
            return False

    def _build_world_msg(self):
        g = self.game
        drops = [{'id': d.id, 'x': d.x, 'y': d.y, 'iid': d.iid, 'cnt': d.cnt} for d in g.world_drops]
        return {
            't': 'world',
            'world_size': g.world_size,
            'world': g.world,
            'walls': getattr(g, 'walls', None),
            'sy': g.sy,
            'biome': g.biome,
            'hardmode': g.hardmode,
            'time': g.time,
            'px': g.player.x, 'py': g.player.y,
            'nick': self.nickname,
            'drops': drops,
            'chests': {f"{k[0]},{k[1]}": v for k, v in g.chests.items()},
            'pvp': getattr(g, 'pvp', False),
        }

    def _host_loop(self):
        try:
            self.sock.settimeout(0.25)
        except Exception:
            pass
        while self.running and self.mode == 'host':
            # приём новых клиентов
            c = None; addr = None
            try:
                c, addr = self.sock.accept()
            except socket.timeout:
                pass
            except Exception:
                pass
            if c is not None:
                if len(self.clients) >= MAX_PLAYERS - 1:
                    # лимит достигнут — отклоняем
                    try:
                        self._send(c, {'t': 'full'})
                        c.close()
                    except Exception:
                        pass
                else:
                    try:
                        c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        c.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                        c.settimeout(2.0)
                        cid = self.next_id; self.next_id += 1
                        self._send(c, self._build_world_msg())
                        self._send(c, {'t': 'welcome', 'id': cid, 'nick': self.nickname,
                                       'pvp': getattr(self.game, 'pvp', False)})
                        self.clients[cid] = {'sock': c, 'addr': addr, 'nick': 'Игрок', 'id': cid,
                                             'x': 0, 'y': 0, 'hp': 100, 'pvp': False,
                                             'kills': 0, 'ping': 0, 'alive': True}
                        threading.Thread(target=self._client_reader, args=(cid,), daemon=True).start()
                        self.status = f'Игрок подключился ({len(self.clients)+1}/{MAX_PLAYERS})'
                    except Exception:
                        try: c.close()
                        except Exception: pass
            # чистка отключившихся
            for cid in list(self.clients.keys()):
                entry = self.clients[cid]
                if not entry.get('alive'):
                    self.clients.pop(cid, None)
                    try: entry['sock'].close()
                    except Exception: pass
                    self._bcast({'t': 'leave', 'id': cid, 'nick': entry.get('nick', '?')}, exclude=cid)
                    try: self.game._add_chat(f"* {entry.get('nick','?')} покинул игру")
                    except Exception: pass
            self.connected = len(self.clients) > 0
            time.sleep(0.02)

    def _client_reader(self, cid):
        """Поток чтения одного клиента хостом."""
        entry = self.clients.get(cid)
        if not entry:
            return
        sock = entry['sock']
        while self.running and entry.get('alive') and self.mode == 'host':
            try:
                msg = self._recv(sock)
            except socket.timeout:
                continue  # просто нет данных — это нормально
            except Exception:
                entry['alive'] = False
                break
            if msg is None:
                entry['alive'] = False
                break
            with self.lock:
                self.inbox.append((cid, msg))

    def start_client(self, ip, port=None):
        # ip может быть "1.2.3.4" или "1.2.3.4:25565"
        raw = (ip or '127.0.0.1').strip()
        if ':' in raw and raw.count(':') == 1:
            host_part, port_part = raw.rsplit(':', 1)
            if port_part.isdigit():
                raw = host_part
                port = int(port_part)
        ip = raw
        if port:
            self.port = int(port)
        self.last_host_ip = f'{ip}:{self.port}'
        self.stop(keep_nick=True)
        self.mode = 'client'
        self.my_id = 2
        self.was_client = True
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.sock.settimeout(self.connect_timeout)
        try:
            self.sock.connect((ip, self.port))
            self.sock.settimeout(2.0)  # чуть больше для пинга по интернету
            self.running = True
            self.connected = True
            self.status = f'Подключено к {ip}:{self.port}'
            self.thread = threading.Thread(target=self._client_loop, daemon=True)
            self.thread.start()
            self._send(self.sock, {'t': 'hello', 'id': 2, 'nick': self.nickname})
            return True
        except Exception as e:
            self.status = f'Не удалось подключиться: {e}'
            self.mode = None
            self.connected = False
            return False

    def try_reconnect(self):
        if not self.last_host_ip:
            return False
        return self.start_client(self.last_host_ip)

    def _client_loop(self):
        while self.running and self.mode == 'client':
            try:
                msg = self._recv(self.sock)
            except socket.timeout:
                continue  # просто нет данных — это нормально
            except Exception:
                self.status = 'Связь потеряна — R для реконнекта'
                self.connected = False
                break
            if msg is None:
                self.status = 'Связь потеряна — R для реконнекта'
                self.connected = False
                break
            with self.lock:
                self.inbox.append((None, msg))

    def send(self, obj):
        # хост рассылает всем клиентам, клиент шлёт хосту
        if self.mode == 'host':
            self._bcast(obj)
            return True
        sock = self.sock
        if sock and self.connected:
            return self._send(sock, obj)
        return False

    def _bcast(self, obj, exclude=None):
        """Разослать всем подключённым клиентам (для хоста)."""
        for cid, entry in list(self.clients.items()):
            if exclude is not None and cid == exclude:
                continue
            if not entry.get('alive'):
                continue
            if not self._send(entry['sock'], obj):
                entry['alive'] = False

    def _send_to(self, cid, obj):
        entry = self.clients.get(cid)
        if entry and entry.get('alive'):
            return self._send(entry['sock'], obj)
        return False

    def kick(self, cid):
        """Хост кикает игрока."""
        entry = self.clients.get(cid)
        if not entry:
            return False
        nick = entry.get('nick', '?')
        self._send_to(cid, {'t': 'kick'})
        entry['alive'] = False
        try: entry['sock'].close()
        except Exception: pass
        self._bcast({'t': 'leave', 'id': cid, 'nick': nick}, exclude=cid)
        try: self.game._add_chat(f"* {nick} кикнут с сервера")
        except Exception: pass
        return True

    def poll(self):
        with self.lock:
            msgs = list(self.inbox)
            self.inbox.clear()
        return msgs

    def stop(self, keep_nick=False):
        self.running = False
        self.connected = False
        _beacon_tx.stop()  # хост перестаёт объявлять сервер в LAN
        for s in (self.conn, self.sock):
            if s:
                try: s.close()
                except Exception: pass
        for entry in self.clients.values():
            try: entry['sock'].close()
            except Exception: pass
        self.conn = None
        self.sock = None
        self.mode = None
        self.remote = None
        self.clients = {}
        self.players = {}
        self.status = ''
        self.inbox.clear()
        self.ping_ms = 0

# ==================== ИГРА ====================
# ==================== МАЯК СЕРВЕРОВ (LAN-обнаружение для браузера) ====================
BEACON_PORT = NET_PORT + 1  # UDP: хост объявляет себя, браузер слушает

class BeaconSender:
    """Хост раз в 2 секунды рассылает UDP-объявление о сервере."""
    def __init__(self):
        self.sock = None
        self.running = False
        self.thread = None
        self.info = {}
    def start(self, port, nick, size):
        self.stop()
        self.info = {'name': f'Мир {nick}', 'port': int(port), 'nick': nick, 'size': size}
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            self.running = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
        except Exception:
            self.sock = None
    def _loop(self):
        payload = json.dumps(self.info).encode('utf-8')
        while self.running:
            try:
                self.sock.sendto(payload, ('<broadcast>', BEACON_PORT))
            except Exception:
                try:
                    self.sock.sendto(payload, ('127.0.0.255', BEACON_PORT))
                except Exception:
                    pass
            time.sleep(2.0)
    def stop(self):
        self.running = False
        if self.sock:
            try: self.sock.close()
            except Exception: pass
        self.sock = None

class BeaconListener:
    """Браузер серверов: слушает UDP-объявления, хранит живые (6 секунд)."""
    def __init__(self):
        self.servers = {}  # addr -> {'info':…, 'seen': t}
        self.sock = None
        self.running = False
        self.lock = threading.Lock()
    def start(self):
        self.stop()
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                self.sock.bind(('', BEACON_PORT))
            except Exception:
                self.sock.bind(('0.0.0.0', BEACON_PORT))
            self.sock.settimeout(1.0)
            self.running = True
            threading.Thread(target=self._loop, daemon=True).start()
        except Exception:
            self.sock = None
    def _loop(self):
        while self.running:
            try:
                data, addr = self.sock.recvfrom(2048)
                info = json.loads(data.decode('utf-8'))
                if isinstance(info, dict) and 'port' in info:
                    with self.lock:
                        self.servers[(addr[0], int(info['port']))] = {'info': info, 'seen': time.time()}
            except socket.timeout:
                pass
            except Exception:
                time.sleep(0.2)
            with self.lock:
                now = time.time()
                dead = [a for a, v in self.servers.items() if now - v['seen'] > 6.0]
                for a in dead:
                    del self.servers[a]
    def live(self):
        """Активные серверы: [(ip, info_dict), …]."""
        with self.lock:
            return [(a[0], dict(v['info'])) for a, v in self.servers.items()]
    def stop(self):
        self.running = False
        if self.sock:
            try: self.sock.close()
            except Exception: pass
        self.sock = None
        with self.lock:
            self.servers = {}

_beacon_tx = BeaconSender()
_beacon_rx = BeaconListener()

class Game:
    def __init__(self):
        self.screen = pygame.display.set_mode((WIDTH, HEIGHT))
        pygame.display.set_caption("Mini Terraria HD Extended Plus")
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont(None, 24); self.font_s = pygame.font.SysFont(None, 18)
        self.font_b = pygame.font.SysFont(None, 48); self.font_menu = pygame.font.SysFont(None, 64)
        self.state = 'menu'; self.menu_selection = 0
        self.size_selection = 0
        self.size_items = [
            ('Маленький', 'small', '400 × 200'),
            ('Средний', 'medium', '700 × 300'),
            ('Большой', 'large', '1100 × 450'),
            ('Огромный', 'huge', '1600 × 500'),
        ]
        self.mode_selection = 0; self.pending_size = None
        self.mode_items = [
            ('Выживание', 'survival', 'Обычный режим: крафт, враги, урон'),
            ('Креатив', 'creative', 'Все предметы бесконечно, урона нет'),
        ]
        self.mode = 'survival'
        self.creative_tab = 0; self.creative_scroll = 0; self._creative_ui = None
        self.settings_selection = 0; self.waiting_for_key = None; self.controls_scroll = 0
        self.menu_items = ['Играть', 'Мультиплеер', 'Рекорды', 'Серверы', 'Настройки', 'Управление', 'Выход']
        self.leaderboard_selection = 0
        self.browser_selection = 0
        self.browser_lan = {}     # addr -> {'name','port','nick','players','size'}
        self.browser_recent = []  # список недавних 'ip:port'
        self.current_slot = None
        self.slot_selection = 0
        self.confirm_delete_slot = None  # index or None
        self.slot_items = ['Слот 1', 'Слот 2', 'Слот 3', 'Назад']
        self.mp_selection = 0
        self.mp_items = ['Создать хост', 'Подключиться', 'Реконнект', 'Назад']
        self.join_ip = '127.0.0.1'
        self.join_typing = False
        self.nick_typing = False
        self.net = NetworkManager(self)
        self.net_tick = 0
        self.is_client = False
        self.world_drops = []
        self.chat_log = []  # (text, life)
        self.chat_open = False
        self.chat_input = ''
        self.settings_actions = [
            'volume', 'ui_scale', 'particle_quality', 'light_quality', 'render_distance'
        ] + list(DEFAULT_BINDINGS.keys()) + ['back']
        self.drag_slot = None; self.drag_item = None; self.drag_mouse = (0, 0)
        self.show_map = False; self.autosave_timer = AUTOSAVE_INTERVAL
        self.chest_ui = None; self.door_open_state = {}; self.boss_intro_timer = 0
        self.hardmode = False
        self.reset('medium')

    def reset(self, size='medium', mode='survival'):
        global WORLD_W, WORLD_H
        WORLD_W, WORLD_H = WORLD_SIZES[size]
        self.world_size = size
        self.mode = mode  # 'survival' или 'creative'
        self.creative_tab = 0; self.creative_scroll = 0; self._creative_ui = None
        _block_cache.clear()
        self.world, self.sy, self.biome, gen_walls, gen_chests = generate_world(hardmode=False)
        self.walls = gen_walls
        self.player = Player()
        cx = WORLD_W // 2

        def _dry_col(tx0, max_off=90):
            """Ближайшая к tx0 сухая колонка: твёрдая опора + 3 тайла воздуха над ней (не вода)."""
            for off in range(0, max_off):
                for tx in ((tx0 + off, tx0 - off) if off else (tx0,)):
                    if 10 <= tx < WORLD_W - 10:
                        ty0 = self.sy[tx]
                        if BLOCKS[self.world[tx][ty0]]['solid'] and all(self.world[tx][ty0 - k] == AIR for k in (1, 2, 3)):
                            return tx
            return None

        # спавн игрока только на суше (генерация ставит озёра вокруг центра мира!)
        start_x = _dry_col(cx)
        if start_x is None: start_x = cx
        self.player.x = start_x * TILE; self.player.y = self.sy[start_x] * TILE - self.player.h  # вплотную к земле
        self.player.respawn_x = self.player.x; self.player.respawn_y = self.player.y
        global inv
        inv = Inventory(50)
        inv.add(WOOD_PICK, 1); inv.add(WOOD_SWORD, 1)
        inv.add(TORCH, 15); inv.add(HEALTH_POTION, 3); inv.add(PLANKS, 20)
        self.enemies = []; self.projectiles = []; self.particles = []; self.floats = []
        self.world_drops = []
        self.pet = None; self.npcs = []; self.critters = []
        # NPC — на разных сухих колонках рядом со стартом, не в воде и не в блоках
        npc_spots = []
        for off in range(5, 120):
            for tx in (start_x + off, start_x - off):
                if 10 <= tx < WORLD_W - 10 and tx not in npc_spots:
                    ty0 = self.sy[tx]
                    if BLOCKS[self.world[tx][ty0]]['solid'] and all(self.world[tx][ty0 - k] == AIR for k in (1, 2, 3)):
                        npc_spots.append(tx)
            if len(npc_spots) >= 3: break
        while len(npc_spots) < 3:  # редкий случай — на стартовой колонке со сдвигом
            npc_spots.append(start_x)
        for kind, tx in zip(('guide', 'merchant', 'nurse'), npc_spots):
            self.npcs.append(NPC(tx*TILE, self.sy[tx]*TILE - 66, kind))  # 66 = высота NPC (~3 блока)
        self.chests = {}
        num_chests = max(10, WORLD_W // 20)
        for _ in range(num_chests):
            for _try in range(20):
                tx = random.randint(10, WORLD_W-10); ty = random.randint(self.sy[tx]+5, WORLD_H-5)
                if self.world[tx][ty] == AIR and (tx,ty) not in self.chests:
                    if tx+1 < WORLD_W and BLOCKS[self.world[tx][ty+1]]['solid']:
                        self.world[tx][ty] = CHEST
                        self.chests[(tx,ty)] = generate_chest_loot()
                        break
        for (gx, gy), loot in gen_chests.items():
            if 0 <= gx < WORLD_W and 0 <= gy < WORLD_H:
                self.world[gx][gy] = CHEST
                self.chests[(gx, gy)] = loot
        self.structure_chests = set(STRUCTURE_CHESTS)
        self.meteors = []; self.meteor_done = False
        self.stars = []; self.star_timer = random.randint(300, 900)
        self.time = DAY_LENGTH // 4; self.boss = None
        self.days_played = 1
        self.stats = {'mined':0,'placed':0,'killed':0,'crafted':0,'deaths':0,'bosses':0}
        # туториал: активен, пока игрок не пройдёт все шаги (запоминается в настройках)
        self.tut_active = not settings.tutorial_done
        self.tut_step = 0; self.tut_timer = 0
        self.tut_moved = 0.0; self.tut_px = self.player.x
        self.tut_inv_open = False; self.tut_torch = False
        self.tut_base = None  # снимок статистики на старте шага (для дельт)
        self.pvp = False; self.pvp_kills = 0; self.pending_pvp_attacker = None
        self.achieved = set(); self.ach_popup = None; self.ach_timer = 0
        self.msg = ""; self.msg_timer = 0
        self.show_inv = False; self.show_craft = False
        self.trash_item = None  # мусорка (как в террарии): хранит предмет до следующего
        self.show_stats = False; self.show_shop = None
        self.craft_scroll = 0; self.weather = 'clear'; self.weather_timer = 0
        self.spawn_timer = 0; self.mouse_world = (0,0)
        self.break_progress = {}; self.mouse_held = False; self.rmouse_held = False
        self.attack_cooldown = 0; self.eye_summoned = False; self.eye_defeated = False
        self.camx, self.camy = 0.0, 0.0; self.state = 'menu'
        self.blood_moon = False; self.blood_moon_checked = False
        self.pause_selection = 0
        self.pause_items = ['Продолжить', 'Сохранить', 'Настройки', 'Главное меню', 'Выход']
        self.settings_from_pause = False
        self.drag_slot = None; self.drag_item = None; self.show_map = False
        self.chest_ui = None; self.door_open_state = {}; self.boss_intro_timer = 0
        self.water_level = [[0]*WORLD_H for _ in range(WORLD_W)]
        self.water_cells = set(); self.water_tick = 0
        self._init_water()
        self.lava_level = [[0]*WORLD_H for _ in range(WORLD_W)]
        self.lava_cells = set(); self.lava_tick = 0
        self._init_lava()
        self.light = [[0.0]*WORLD_H for _ in range(WORLD_W)]
        self.light_col = [[(0,0,0) for _ in range(WORLD_H)] for _ in range(WORLD_W)]
        self.light_dirty = True; self.light_timer = 0
        self._compute_light()

    def _init_water(self):
        self.water_cells.clear()
        for x in range(WORLD_W):
            for y in range(WORLD_H):
                if self.world[x][y] == WATER:
                    self.water_level[x][y] = 8; self.water_cells.add((x, y))
                else: self.water_level[x][y] = 0

    def _init_lava(self):
        self.lava_cells.clear()
        for x in range(WORLD_W):
            for y in range(WORLD_H):
                if self.world[x][y] == LAVA:
                    self.lava_level[x][y] = 8; self.lava_cells.add((x, y))
                else: self.lava_level[x][y] = 0

    def _update_water(self):
        if not self.water_cells: return
        active = [(x, y) for (x, y) in self.water_cells
                  if 0 <= x < WORLD_W and 0 <= y < WORLD_H
                  and self.world[x][y] == WATER and self.water_level[x][y] > 0]
        if not active:
            self.water_cells.clear(); return
        new_levels = {}; next_cells = set()
        for (x, y) in active:
            lvl = self.water_level[x][y]; is_source = (lvl >= 8)
            ny = y + 1; poured_down = False
            if ny < WORLD_H and self.world[x][ny] in (AIR, WATER):
                can_give = 8 if is_source else lvl
                if can_give > 0:
                    cur_below = new_levels.get((x, ny), self.water_level[x][ny])
                    space = 8 - cur_below
                    if space > 0:
                        give = min(can_give, space)
                        new_levels[(x, ny)] = cur_below + give
                        next_cells.add((x, ny)); next_cells.add((x, y))
                        new_levels[(x, y)] = lvl; poured_down = True
            if not poured_down:
                if is_source: give_each = 8
                else:
                    if lvl <= 1: new_levels[(x, y)] = lvl; next_cells.add((x, y)); continue
                    give_each = lvl - 1
                for dx in (-1, 1):
                    nx = x + dx
                    if not (0 <= nx < WORLD_W): continue
                    if self.world[nx][y] not in (AIR, WATER): continue
                    cur = new_levels.get((nx, y), self.water_level[nx][y])
                    space = 8 - cur
                    if space <= 0: continue
                    down_open = (y+1 < WORLD_H and self.world[nx][y+1] in (AIR, WATER))
                    target = 8 if down_open else give_each
                    want = min(target, space)
                    if want <= 0: continue
                    new_levels[(nx, y)] = cur + want
                    next_cells.add((nx, y))
                    if not is_source:
                        lvl -= 1
                        if lvl <= 0: new_levels[(x, y)] = 0; break
                if (x, y) not in new_levels: new_levels[(x, y)] = max(0, lvl)
                elif not is_source and lvl > 0: new_levels[(x, y)] = lvl
                if new_levels.get((x, y), 0) > 0: next_cells.add((x, y))
        for (x, y), target_lvl in new_levels.items():
            if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): continue
            cur_lvl = self.water_level[x][y]
            if target_lvl > cur_lvl: new_lvl = min(target_lvl, cur_lvl + 1)
            elif target_lvl < cur_lvl: new_lvl = max(target_lvl, cur_lvl - 1)
            else: new_lvl = cur_lvl
            if new_lvl <= 0:
                if self.world[x][y] == WATER: self.world[x][y] = AIR
                self.water_level[x][y] = 0
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        nx, ny = x+dx, y+dy
                        if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H: next_cells.add((nx, ny))
            else:
                if self.world[x][y] == AIR: self.world[x][y] = WATER
                if self.world[x][y] == WATER:
                    if cur_lvl >= 8: self.water_level[x][y] = 8
                    else: self.water_level[x][y] = min(8, new_lvl)
                    next_cells.add((x, y))
        valid = set()
        for (x, y) in next_cells:
            if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): continue
            valid.add((x, y))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nx, ny = x+dx, y+dy
                    if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H: valid.add((nx, ny))
        self.water_cells = valid

    def _update_lava(self):
        if not self.lava_cells: return
        # лимит 2000 ячеек за шаг: лавовый океан в аду не должен съедать кадр;
        # необработанные ячейки остаются в set и обрабатываются на следующих шагах
        active = []
        for (x, y) in self.lava_cells:
            if 0 <= x < WORLD_W and 0 <= y < WORLD_H \
               and self.world[x][y] == LAVA and self.lava_level[x][y] > 0:
                active.append((x, y))
                if len(active) >= 2000: break
        if not active:
            self.lava_cells.clear(); return
        gone = []
        new_levels = {}; next_cells = set()
        for (x, y) in active:
            lvl = self.lava_level[x][y]; is_source = (lvl >= 8)
            ny = y + 1; poured_down = False
            if ny < WORLD_H and self.world[x][ny] == AIR:
                can_give = 8 if is_source else lvl
                if can_give > 0:
                    cur_below = new_levels.get((x, ny), self.lava_level[x][ny])
                    space = 8 - cur_below
                    if space > 0:
                        give = min(can_give, space)
                        new_levels[(x, ny)] = cur_below + give
                        next_cells.add((x, ny)); next_cells.add((x, y))
                        new_levels[(x, y)] = lvl; poured_down = True
            if not poured_down:
                if is_source: give_each = 8
                else:
                    if lvl <= 2: new_levels[(x, y)] = lvl; next_cells.add((x, y)); continue
                    give_each = lvl - 2
                for dx in (-1, 1):
                    nx = x + dx
                    if not (0 <= nx < WORLD_W): continue
                    if self.world[nx][y] != AIR: continue
                    cur = new_levels.get((nx, y), self.lava_level[nx][y])
                    space = 8 - cur
                    if space <= 0: continue
                    want = min(give_each, space)
                    if want <= 0: continue
                    new_levels[(nx, y)] = cur + want
                    next_cells.add((nx, y))
                    if not is_source:
                        lvl -= 2
                        if lvl <= 0: new_levels[(x, y)] = 0; break
                if (x, y) not in new_levels: new_levels[(x, y)] = max(0, lvl)
                elif not is_source and lvl > 0: new_levels[(x, y)] = lvl
                if new_levels.get((x, y), 0) > 0: next_cells.add((x, y))
        for (x, y), target_lvl in new_levels.items():
            if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): continue
            cur_lvl = self.lava_level[x][y]
            if target_lvl > cur_lvl: new_lvl = min(target_lvl, cur_lvl + 1)
            elif target_lvl < cur_lvl: new_lvl = max(target_lvl, cur_lvl - 1)
            else: new_lvl = cur_lvl
            if new_lvl <= 0:
                if self.world[x][y] == LAVA: self.world[x][y] = AIR
                self.lava_level[x][y] = 0
                self.light_dirty = True
                gone.append((x, y))
            else:
                if self.world[x][y] == AIR: self.world[x][y] = LAVA
                if self.world[x][y] == LAVA:
                    if cur_lvl >= 8: self.lava_level[x][y] = 8
                    else: self.lava_level[x][y] = min(8, new_lvl)
                    next_cells.add((x, y))
                    self.light_dirty = True
        # будим соседей только вокруг исчезнувшей лавы — 3×3-расширение
        # вокруг каждой ячейки давало ~90% времени шага лавы
        valid = set(next_cells)
        for (x, y) in gone:
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nx, ny = x+dx, y+dy
                    if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H: valid.add((nx, ny))
        # ячейки, не попавшие в этот шаг из-за лимита, остаются активными
        if len(self.lava_cells) > len(active):
            processed = set(active)
            for (x, y) in self.lava_cells:
                if (x, y) not in processed and 0 <= x < WORLD_W and 0 <= y < WORLD_H:
                    valid.add((x, y))
        self.lava_cells = valid

    def _check_lava_water(self):
        # контакт лавы и воды симметричен: одного цикла по лаве достаточно
        # (второй цикл по всей воде дублировал его и ел кадры на океанах)
        if not self.lava_cells or not self.water_cells: return
        for (x, y) in list(self.lava_cells):
            if not (0 <= x < WORLD_W and 0 <= y < WORLD_H): continue
            if self.world[x][y] != LAVA: continue
            for dx, dy in ((0,1),(0,-1),(1,0),(-1,0)):
                nx, ny = x+dx, y+dy
                if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                    if self.world[nx][ny] == WATER:
                        self.world[x][y] = OBSIDIAN; self.lava_level[x][y] = 0
                        self.lava_cells.discard((x, y))
                        self.world[nx][ny] = OBSIDIAN; self.water_level[nx][ny] = 0
                        self.water_cells.discard((nx, ny))
                        self.light_dirty = True
                        break

    def _compute_light(self):
        # небесный свет плавно слабеет к ночи (закат/рассвет — промежуточная сила)
        sky_power = 1.0 - 0.8 * _nightness(self.time / DAY_LENGTH)
        # Оптимизация: только видимая область + margin (зависит от качества света)
        margins = (2, 4, 6)
        margin = margins[max(0, min(2, settings.light_quality))]
        tx0 = max(0, int(self.camx // TILE) - margin)
        tx1 = min(WORLD_W, int((self.camx + WIDTH) // TILE) + margin)
        ty0 = max(0, int(self.camy // TILE) - margin)
        ty1 = min(WORLD_H, int((self.camy + HEIGHT) // TILE) + margin)
        # переиспользуем массивы света (не аллоцируем весь мир каждый раз)
        if (not hasattr(self, 'light') or len(self.light) != WORLD_W
                or (self.light and len(self.light[0]) != WORLD_H)):
            self.light = [[0.0]*WORLD_H for _ in range(WORLD_W)]
            self.light_col = [[(150, 190, 255) for _ in range(WORLD_H)] for _ in range(WORLD_W)]
        light = self.light
        light_col = self.light_col
        for x in range(tx0, tx1):
            for y in range(ty0, ty1):
                light[x][y] = 0.0
        # Небесный свет: у каждой колонки ищем «глубину открытого неба» —
        # первый непрозрачный блок сверху. Ниже него небесного света нет,
        # даже если верх видимой области — подземелье (иначе свет «протекал» в пещеры).
        for x in range(tx0, tx1):
            sky_end = WORLD_H
            for y in range(0, min(WORLD_H, ty0 + 1)):
                if BLOCKS[self.world[x][y]]['opaque']:
                    sky_end = y
                    break
            lvl = sky_power
            for y in range(0, ty0):  # невидимая часть столба: только ослабление водой
                if y >= sky_end:
                    lvl = 0.0
                    break
                if self.world[x][y] == WATER:
                    lvl *= 0.75
            for y in range(ty0, ty1):
                if y >= sky_end or lvl <= 0.02:
                    break
                light[x][y] = lvl
                light_col[x][y] = (150, 190, 255)
                if self.world[x][y] == WATER:
                    lvl *= 0.75
        sources = []
        for x in range(tx0, tx1):
            for y in range(ty0, ty1):
                b = self.world[x][y]
                if b == TORCH: sources.append((x, y, 1.2, (255, 200, 100)))
                elif b == LANTERN: sources.append((x, y, 1.6, (255, 220, 140)))
                elif b == LAVA: sources.append((x, y, 1.1, (255, 130, 40)))
                elif b == FURNACE: sources.append((x, y, 0.9, (255, 150, 60)))
        # факел в руке подсвечивает пространство вокруг игрока (как в Террарии)
        sel_t = inv.get_selected()
        if sel_t and sel_t[0] == TORCH:
            ptx_l = min(WORLD_W - 1, max(0, int(self.player.x // TILE)))
            pty_l = min(WORLD_H - 1, max(0, int((self.player.y + self.player.h // 2) // TILE)))
            sources.append((ptx_l, pty_l, 1.1, (255, 200, 100)))
        for sx, sy2, power, color in sources:
            q = deque([(sx, sy2, power)])
            seen = set()
            while q:
                cx, cy, p = q.popleft()
                if p <= 0.05: continue
                if (cx, cy) in seen: continue
                seen.add((cx, cy))
                if not (0 <= cx < WORLD_W and 0 <= cy < WORLD_H): continue
                if p > light[cx][cy]:
                    light[cx][cy] = p
                    light_col[cx][cy] = color
                    for dx, dy in ((0,1),(0,-1),(1,0),(-1,0)):
                        nx, ny = cx+dx, cy+dy
                        if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                            if BLOCKS[self.world[nx][ny]]['opaque']: continue
                            q.append((nx, ny, p * 0.85))
        self.light = light
        self.light_col = light_col
        self.light_dirty = False
        self._light_version = getattr(self, '_light_version', 0) + 1

    def _spawn_ambient_particles(self):
        if random.random() < 0.10:
            px = self.camx + random.randint(0, WIDTH)
            py = self.camy + random.randint(-100, HEIGHT // 2)
            tx, ty = int(px // TILE), int(py // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                if self.world[tx][ty] == LEAVES:
                    self.particles.append(Particle(px, py, random.uniform(-0.5, 0.5), 0.8,
                        (80 + random.randint(0,40), 200 + random.randint(0,30), 80), 360, 3, 0.02))
        if random.random() < 0.08:
            px = self.camx + random.randint(0, WIDTH)
            py = self.camy + random.randint(0, HEIGHT)
            tx, ty = int(px // TILE), int(py // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                if self.world[tx][ty] == WATER:
                    self.particles.append(Particle(px, py, random.uniform(-0.3, 0.3),
                        random.uniform(-1.5, -0.8), (200, 220, 255), 180, 2, -0.02))
        if random.random() < 0.15:
            px = self.camx + random.randint(0, WIDTH)
            py = self.camy + random.randint(0, HEIGHT)
            tx, ty = int(px // TILE), int(py // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                if self.world[tx][ty] == TORCH:
                    self.particles.append(Particle(px + random.uniform(-6, 6), py + random.uniform(-10, -4),
                        random.uniform(-1, 1), random.uniform(-2.5, -1), (255, 200, 80), 50, 2, 0.15))
        if random.random() < 0.10:
            px = self.camx + random.randint(0, WIDTH)
            py = self.camy + random.randint(0, HEIGHT)
            tx, ty = int(px // TILE), int(py // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                if self.world[tx][ty] == LAVA:
                    self.particles.append(Particle(px + random.uniform(-4, 4), py - random.uniform(0, 8),
                        random.uniform(-1, 1), random.uniform(-3, -1), (255, 120, 40), 60, 2, 0.1))

    def update(self):
        self._process_net()
        # клиент не автосейвит чужой мир
        if not self.is_client:
            self.autosave_timer -= 1
            if self.autosave_timer <= 0:
                self.save(silent=True); self.autosave_timer = AUTOSAVE_INTERVAL
        self.water_tick += 1
        if self.water_tick % 2 == 0: self._update_water()      # 30/сек (при 60 Гц)
        self.lava_tick += 1
        if self.lava_tick % 6 == 0: self._update_lava()        # 10/сек (при 60 Гц)
        if self.lava_tick % 15 == 0: self._check_lava_water()  # контакт лавы/воды — 4/сек, точности хватает
        self.light_timer += 1
        # качество света: 0=редко, 1=средне, 2=часто
        light_intervals = (900, 480, 180)  # реже пересчёт = выше FPS
        li = light_intervals[max(0, min(2, settings.light_quality))]
        if self.light_dirty or self.light_timer % li == 0:
            self._compute_light()
        prev_time = self.time
        self.time = (self.time + 1) % DAY_LENGTH
        if self.time < prev_time:  # полночь → новый день
            self.days_played = getattr(self, 'days_played', 1) + 1
        self._update_tutorial()
        is_night = self.time > DAY_LENGTH * 0.6
        if self.boss_intro_timer > 0: self.boss_intro_timer -= 1
        self.weather_timer -= 1
        if self.weather_timer <= 0:
            if random.random() < 0.3: self.weather = 'rain' if self.weather == 'clear' else 'clear'
            self.weather_timer = 30 * 60  # 1 минута на погоду (при 60 Гц)
        if self.weather == 'rain':
            rain_count = (1, 3, 6)[max(0, min(2, settings.particle_quality))]
            for _ in range(rain_count):
                rx = self.camx + random.randint(0, WIDTH); ry = self.camy + random.randint(0, 100)
                self.particles.append(Particle(rx, ry, -1, 15, (150,180,220), 60, 2, 0))
        self.player.update(self.world)
        mx, my = pygame.mouse.get_pos()
        self.mouse_world = (mx + self.camx, my + self.camy)
        # музыка по биому
        self._update_biome_music(is_night)
        # Плавная камера
        target_camx = self.player.x + self.player.w//2 - WIDTH//2
        target_camy = self.player.y + self.player.h//2 - HEIGHT//2
        self.camx += (target_camx - self.camx) * 0.12
        self.camy += (target_camy - self.camy) * 0.12
        # Кровавая луна
        if is_night:
            if not self.blood_moon_checked:
                self.blood_moon_checked = True
                if random.random() < 0.22:  # ~22% шанс каждую ночь
                    self.blood_moon = True
                    set_msg("КРОВАВАЯ ЛУНА! Враги сильнее!")
                    sounds.play('boss_spawn')
        else:
            if self.blood_moon:
                self.blood_moon = False
                set_msg("Кровавая луна закончилась.")
            self.blood_moon_checked = False
        # спавн врагов только на хосте / в соло
        if not self.is_client:
            self.spawn_timer -= 1
            if self.spawn_timer <= 0 and not self.boss:
                self.spawn_timer = 70 if self.blood_moon else 180
                max_e = 25 if self.blood_moon else (15 if self.hardmode else 10)
                if len(self.enemies) < max_e:
                    pwx = int(self.player.x // TILE)
                    pwy = int((self.player.y + self.player.h / 2) // TILE)
                    player_in_water = (0 <= pwx < WORLD_W and 0 <= pwy < WORLD_H
                                       and self.world[pwx][pwy] == WATER)
                    if player_in_water and random.random() < 0.6:
                        # плаваем в воде — пираньи подходят из ближайших водяных колонок
                        pty0 = int(self.player.y // TILE)
                        for _try in range(10):
                            twx = pwx + random.randint(-20, 20)
                            if not (0 <= twx < WORLD_W): continue
                            for tyy in range(max(0, pty0 - 12), min(WORLD_H, pty0 + 12)):
                                if self.world[twx][tyy] == WATER:
                                    self.enemies.append(Enemy(twx * TILE, tyy * TILE + 4, 'piranha'))
                                    break
                            else:
                                continue
                            break
                    else:
                        side = random.choice([-1,1])
                        sx = self.player.x + side * (WIDTH//2 + 100) + random.randint(-200, 200)
                        if 0 <= sx < WORLD_W*TILE:
                            tx = int(sx // TILE)
                            if 0 <= tx < WORLD_W:
                                pty0 = int(self.player.y // TILE)
                                for ty in range(max(0, pty0-12), min(WORLD_H, pty0+12)):
                                    if ty+1 >= WORLD_H: break
                                    b_here = self.world[tx][ty]
                                    # в воде — пираньи (и днём, и ночью)
                                    if b_here == WATER:
                                        if random.random() < 0.5:
                                            self.enemies.append(Enemy(tx*TILE, ty*TILE + 4, 'piranha'))
                                        break
                                    if not BLOCKS[b_here]['solid'] and BLOCKS[self.world[tx][ty+1]]['solid']:
                                        underground = ty > self.sy[tx] + 12
                                        bk = self.biome[tx] if tx < len(self.biome) else 'forest'
                                        if underground:
                                            # в пещерах к обычным мобам добавились светящиеся грибы
                                            kinds = ['bat', 'skeleton', 'glow_shroom']
                                            if self.hardmode or self.blood_moon:
                                                kinds += ['demon', 'fire_slime']
                                            if self.hardmode:
                                                kinds.append('hardmode')
                                        else:
                                            night_pool = ['slime', 'zombie', 'bat', 'skeleton']
                                            if self.hardmode or self.blood_moon:
                                                night_pool += ['demon', 'fire_slime']
                                            if self.hardmode:
                                                night_pool.append('hardmode')
                                            # дневные мобы по биомам: крабы на пляже, ледяные слизни в снегу
                                            day_pool = {'ocean': ['crab', 'crab'], 'snow': ['ice_slime', 'ice_slime'],
                                                        'jungle': ['slime'], 'swamp': ['slime'],
                                                        'desert': ['slime'], 'crimson': ['slime'],
                                                        'forest': ['slime']}.get(bk, ['slime'])
                                            kinds = day_pool + night_pool if is_night else day_pool
                                        self.enemies.append(Enemy(tx*TILE, ty*TILE-30, random.choice(kinds))); break
        view_r = WIDTH + 400
        for e in self.enemies[:]:
            near = abs(e.x - self.player.x) < view_r and abs(e.y - self.player.y) < HEIGHT + 300
            if not self.is_client:
                if near:
                    e.update(self.world, self.player, self.projectiles)
                else:
                    # далеко — упрощённый тик
                    if e.hit_timer > 0: e.hit_timer -= 1
            else:
                if e.hit_timer > 0: e.hit_timer -= 1
                if near: e.anim += 1
            if e.hp <= 0:
                if not self.is_client:
                    self.player.add_xp(e.xp); self.stats['killed'] += 1
                    sounds.play('die')
                    self.unlock('first_blood')
                    if self.stats['killed'] >= 50: self.unlock('slayer_50')
                    # монеты с врагов
                    base_coin = {'slime':2,'zombie':4,'bat':3,'skeleton':6,
                                 'demon':15,'fire_slime':8,'crab':4,'piranha':3,
                                 'ice_slime':3,'glow_shroom':4}.get(e.kind, 10)
                    if self.hardmode: base_coin = int(base_coin * 1.6)
                    if self.blood_moon: base_coin *= 2
                    coin_amt = base_coin + random.randint(0, max(1, base_coin // 2))
                    cxp = e.x + e.w / 2
                    g = coin_amt // 100; rem = coin_amt % 100
                    s2 = rem // 10; m2 = rem % 10
                    if g: self._spawn_drop(cxp, e.y, GOLD_COIN, g)
                    if s2: self._spawn_drop(cxp + random.uniform(-6, 6), e.y, SILVER_COIN, s2)
                    if m2: self._spawn_drop(cxp + random.uniform(-6, 6), e.y, COPPER_COIN, m2)
                    # общий лут на землю
                    if e.kind in ('slime', 'fire_slime', 'ice_slime') and random.random() < 0.7:
                        self._spawn_drop(e.x + e.w/2, e.y, GEL, 1)
                    if e.kind in ('crab', 'piranha') and random.random() < 0.45:
                        self._spawn_drop(e.x + e.w/2, e.y, MEAT, 1)
                    if e.kind == 'glow_shroom':
                        if random.random() < 0.6:
                            self._spawn_drop(e.x + e.w/2, e.y, MUSHROOM, random.randint(1, 2))
                        if random.random() < 0.2:
                            self._spawn_drop(e.x + e.w/2, e.y, MANA_POTION, 1)
                    if e.kind in ('zombie', 'skeleton') and random.random() < 0.35:
                        self._spawn_drop(e.x + e.w/2, e.y, BONE, 1)
                    if e.kind == 'demon' and random.random() < 0.25:
                        self._spawn_drop(e.x + e.w/2, e.y, RUBY, 1)
                    if e.kind == 'fire_slime' and random.random() < 0.3:
                        self._spawn_drop(e.x + e.w/2, e.y, TORCH, 2)
                    for _ in range(8):
                        self.particles.append(Particle(e.x+e.w//2, e.y+e.h//2,
                            random.uniform(-3,3), random.uniform(-4,1), e.color, 60))
                if e in self.enemies:
                    self.enemies.remove(e)
        if self.boss:
            if not self.is_client:
                self.boss.update(self.world, self.player, self.projectiles)
            else:
                if self.boss.hit_timer > 0: self.boss.hit_timer -= 1
                self.boss.anim += 1
            if self.boss.hp <= 0 and not self.is_client:
                boss_kind = self.boss.kind
                self.player.add_xp(self.boss.xp); self.stats['bosses'] += 1
                sounds.play('boss_die')
                was_wall = (boss_kind == 'wall')
                set_msg(f"{self.boss.name} побеждён!"); self.boss = None
                if was_wall and not self.hardmode:
                    self.hardmode = True; set_msg("ХАРДМОД АКТИВИРОВАН!")
                    self.unlock('hardmode')
                self.unlock({'eye':'boss_eye','skeletron':'boss_skeletron',
                             'slime_king':'boss_slime','wall':'boss_wall',
                             'worm':'boss_worm'}.get(boss_kind))
                for _ in range(50):
                    self.particles.append(Particle(self.player.x+random.uniform(-100,100),
                        self.player.y+random.uniform(-100,100), random.uniform(-5,5),
                        random.uniform(-5,5), (255,100,255), 120, 5))
                # ТРОФЕИ БОССОВ: уникальный аксессуар + горсть монет
                acc_drop = {'eye': EYE_TALISMAN, 'skeletron': BONE_BRACER,
                            'slime_king': SLIME_CORE, 'wall': FLESH_FANG,
                            'worm': WORM_FANG}.get(boss_kind)
                coin_amt = {'eye': 150, 'skeletron': 200, 'slime_king': 120, 'wall': 350,
                            'worm': 300}.get(boss_kind, 100)
                px0 = self.player.x; py0 = self.player.y - 20
                self._spawn_drop(px0 - 30, py0, GOLD_INGOT, 5)
                self._spawn_drop(px0 - 10, py0, DIAMOND, 3)
                if acc_drop:
                    self._spawn_drop(px0 + 10, py0, acc_drop, 1)
                    set_msg(f"Трофей: {item_name(acc_drop)}")
                if boss_kind == 'worm':  # звёзды на звёздный посох
                    self._spawn_drop(px0 + 85, py0, STAR, 3)
                g = coin_amt // 100; rem = coin_amt % 100
                s2 = rem // 10; m2 = rem % 10
                if g: self._spawn_drop(px0 + 30, py0, GOLD_COIN, g)
                if s2: self._spawn_drop(px0 + 45, py0, SILVER_COIN, s2)
                if m2: self._spawn_drop(px0 + 60, py0, COPPER_COIN, m2)
                self._spawn_drop(px0 + 70, py0, HEALTH_POTION, 2)
                # МЕТЕОРИТ: после первого убитого босса с неба падает метеорит
                if not getattr(self, 'meteor_done', False):
                    self.meteor_done = True
                    mtx = random.randint(int(WORLD_W * 0.2), int(WORLD_W * 0.8))
                    self.meteors.append(MeteorFall(mtx))
                    set_msg("В небе загорелся метеорит!")
        # метеориты: падение и удар о землю
        for m in getattr(self, 'meteors', [])[:]:
            m.update(self)
            if m.dead and m in self.meteors: self.meteors.remove(m)
        # падающие звёзды: только ночью, на хосте/в соло
        if not self.is_client:
            self.star_timer = getattr(self, 'star_timer', 300) - 1
            if is_night and self.star_timer <= 0 and len(getattr(self, 'stars', [])) < 3:
                self.star_timer = random.randint(200, 700)
                ptx0 = int(self.player.x // TILE)
                stx = random.randint(max(0, ptx0 - 60), min(WORLD_W - 1, ptx0 + 60))
                self.stars.append(StarFall(stx))
        for st in getattr(self, 'stars', [])[:]:
            st.update(self)
            if st.dead and st in self.stars: self.stars.remove(st)
        # сундук закрывается, если ушли далеко; «взятый» предмет возвращаем в слот
        if self.chest_ui is not None:
            dxc = abs(self.player.x + self.player.w / 2 - (self.chest_ui.x + TILE / 2))
            dyc = abs(self.player.y + self.player.h / 2 - (self.chest_ui.y + TILE / 2))
            if dxc > 9 * TILE or dyc > 9 * TILE:
                if self.drag_item and self.drag_slot:
                    self._set_slot_item(*self.drag_slot, self.drag_item)
                    self.drag_item = None; self.drag_slot = None
                self.chest_ui = None
        for p in self.projectiles[:]:
            p.update(self.world)
            if p.dead:
                if p in self.projectiles: self.projectiles.remove(p)
                continue
            if p.owner == 'player':
                for e in self.enemies:
                    if pygame.Rect(p.x-p.radius, p.y-p.radius, p.radius*2, p.radius*2).colliderect(pygame.Rect(e.x, e.y, e.w, e.h)):
                        self._net_hit_enemy(e, p.dmg, (p.vx*0.5, -2))
                        if not p.piercing: p.dead = True
                        break
                if self.boss and not p.dead:
                    if self.boss.kind == 'worm':
                        hit_b = any(math.hypot(p.x - sgx, p.y - sgy) < 14 + p.radius
                                    for sgx, sgy in self.boss.segs)
                    else:
                        hit_b = pygame.Rect(p.x-p.radius, p.y-p.radius, p.radius*2, p.radius*2).colliderect(pygame.Rect(self.boss.x, self.boss.y, self.boss.w, self.boss.h))
                    if hit_b:
                        self._net_hit_boss(p.dmg)
                        if not p.piercing: p.dead = True
                if self.pvp and self.net.mode and not p.dead:
                    for rp in self._net_player_list():
                        if not rp.get('pvp'):
                            continue
                        if pygame.Rect(p.x-p.radius, p.y-p.radius, p.radius*2, p.radius*2).colliderect(
                                pygame.Rect(rp['x'], rp['y'], 20, 44)):
                            self._pvp_attack(rp['id'], p.dmg)
                            add_float(rp['x'] + 10, rp['y'] - 20, str(p.dmg), RED)
                            if not p.piercing: p.dead = True
                            break
            else:
                if pygame.Rect(p.x-p.radius, p.y-p.radius, p.radius*2, p.radius*2).colliderect(self.player.rect()):
                    self.player.take_damage(p.dmg); p.dead = True
            if p.dead and p in self.projectiles: self.projectiles.remove(p)
        # частицы: low реже, high чаще
        particle_intervals = (90, 45, 20)
        pi = particle_intervals[max(0, min(2, settings.particle_quality))]
        if self.water_tick % pi == 0:
            self._spawn_ambient_particles()
        for pt in self.particles[:]:
            pt.update()
            if pt.life <= 0: self.particles.remove(pt)
        # лимит частиц по качеству
        max_particles = (80, 200, 450)[max(0, min(2, settings.particle_quality))]
        if len(self.particles) > max_particles:
            self.particles = self.particles[-max_particles:]
        for ft in self.floats[:]:
            ft.update()
            if ft.life <= 0: self.floats.remove(ft)
        if self.pet: self.pet.update(self.world, self.player, self.enemies)
        for npc in self.npcs: npc.update(self.world)
        self._update_critters(is_night)
        if self.msg_timer > 0: self.msg_timer -= 1
        if self.ach_timer > 0:
            self.ach_timer -= 1
            if self.ach_timer == 0: self.ach_popup = None
        if self.attack_cooldown > 0: self.attack_cooldown -= 1
        _, set_bonus = inv.get_set_bonus()
        tx, ty = int(self.player.x//TILE), int(self.player.y//TILE)
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H and self.world[tx][ty] == LAVA:
            if not (set_bonus and set_bonus.get('lava_immune')): self.player.take_damage(20)
        # шипы-ловушки пирамид, храма и ледяных пещер
        if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H and self.world[tx][ty] == SPIKE:
            self.player.take_damage(18)
            sounds.play('spike')
        # БЕЗДНА: низ мира открыт — в выживании гибель, в креативе свободное падение,
        # а с большой глубины игра возвращает на спавн (обратно лететь слишком далеко)
        if self.player.y > WORLD_H * TILE + 6 * TILE:
            if getattr(self, 'mode', 'survival') == 'creative':
                if self.player.y > WORLD_H * TILE + 40 * TILE:
                    self.player.x = self.player.respawn_x
                    self.player.y = self.player.respawn_y
                    self.player.vx = self.player.vy = 0
                    set_msg("Выпал из мира — телепорт на спавн")
            else:
                self.player.invuln = 0
                self.player.take_damage(99999)
                set_msg("Вы выпали в бездну!")  # поверх «Вы погибли!»
        self.player.x = max(0, min(self.player.x, WORLD_W * TILE - self.player.w))
        if self.player.y < 0: self.player.y = 0
        if self.mouse_held and not (self.show_inv or self.show_craft or self.show_stats or self.show_shop or self.show_map or self.chest_ui):
            self.try_break()
        if self.rmouse_held and not (self.show_inv or self.show_craft or self.show_stats or self.show_shop or self.show_map or self.chest_ui):
            self.try_place()
        # дропы мира
        for d in self.world_drops[:]:
            d.update()
            # коллизия с землёй упрощённо
            tx, ty = int(d.x // TILE), int(d.y // TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H and BLOCKS[self.world[tx][ty]]['solid']:
                d.y = ty * TILE - 2
                d.vy = 0
            if d.life <= 0:
                self.world_drops.remove(d)
                continue
            # подбор
            if abs(d.x - (self.player.x + self.player.w/2)) < 28 and abs(d.y - (self.player.y + self.player.h/2)) < 36:
                if self.is_client and self.net.connected:
                    self.net.send({'t': 'pickup', 'id': d.id})
                else:
                    self._pickup_drop(d)
        # чат таймеры
        for i in range(len(self.chat_log) - 1, -1, -1):
            self.chat_log[i] = (self.chat_log[i][0], self.chat_log[i][1] - 1)
            if self.chat_log[i][1] <= 0:
                self.chat_log.pop(i)
        # сеть: позиция, враги, пинг
        self.net_tick += 1
        if self.net_tick % 120 == 0:
            # периодические проверки достижений
            ty2 = int(self.player.y // TILE)
            if ty2 >= int(WORLD_H * 0.88): self.unlock('hell')
            if coin_count() >= 100: self.unlock('rich')
            if self.stats.get('mined', 0) >= 500: self.unlock('deep_mine')
            if self.stats.get('placed', 0) >= 200: self.unlock('builder')
            if self.player.level >= 10: self.unlock('level_10')
        if self.net.mode and self.net.connected:
            if self.net_tick % 3 == 0:
                payload = {
                    't': 'player',
                    'x': self.player.x, 'y': self.player.y,
                    'hp': self.player.hp, 'facing': self.player.facing,
                    'vx': self.player.vx, 'vy': self.player.vy,
                    'nick': self.net.nickname,
                    'pvp': self.pvp, 'kills': self.pvp_kills,
                    'ping': self.net.ping_ms,
                }
                if self.net.mode == 'host':
                    payload['id'] = 1
                    self.net._bcast(payload)
                else:
                    payload['id'] = self.net.my_id
                    self.net.send(payload)
            if self.net.mode == 'host' and self.net_tick % 60 == 0:
                plist = [{'id': 1, 'nick': self.net.nickname, 'hp': int(self.player.hp),
                          'pvp': self.pvp, 'kills': self.pvp_kills, 'ping': 0}]
                for cid, e in self.net.clients.items():
                    if not e.get('alive'): continue
                    plist.append({'id': cid, 'nick': e.get('nick', '?'), 'hp': e.get('hp', 100),
                                  'pvp': e.get('pvp', False), 'kills': e.get('kills', 0),
                                  'ping': e.get('ping', 0)})
                self.net._bcast({'t': 'players', 'list': plist})
            if self.net.mode == 'host' and self.net_tick % 6 == 0:
                elist = []
                for e in self.enemies:
                    elist.append({
                        'nid': e.nid, 'kind': e.kind,
                        'x': e.x, 'y': e.y, 'hp': e.hp, 'maxhp': e.maxhp,
                        'vx': e.vx, 'vy': e.vy,
                    })
                boss_data = None
                if self.boss:
                    boss_data = {
                        'kind': self.boss.kind, 'x': self.boss.x, 'y': self.boss.y,
                        'hp': self.boss.hp, 'maxhp': self.boss.maxhp, 'name': self.boss.name,
                    }
                    if self.boss.kind == 'worm':
                        boss_data['segs'] = [[round(sg[0], 1), round(sg[1], 1)] for sg in self.boss.segs]
                dlist = [{'id': d.id, 'x': d.x, 'y': d.y, 'iid': d.iid, 'cnt': d.cnt} for d in self.world_drops]
                self.net.send({'t': 'ents', 'enemies': elist, 'boss': boss_data, 'drops': dlist})
            if self.net_tick % 120 == 0:
                self.net._ping_sent_at = time.time()
                self.net.send({'t': 'ping', 'ts': self.net._ping_sent_at})

    def _pickup_drop(self, d):
        if d not in self.world_drops:
            return
        inv.add(d.iid, d.cnt)
        self.world_drops.remove(d)
        sounds.play('craft')
        add_float(d.x, d.y - 10, item_name(d.iid), GREEN)
        if self.net.mode == 'host' and self.net.connected:
            self.net.send({'t': 'drop_gone', 'id': d.id})

    def _spawn_drop(self, x, y, iid, cnt=1):
        d = WorldDrop(x, y, iid, cnt)
        self.world_drops.append(d)
        if self.net.mode == 'host' and self.net.connected:
            self.net.send({'t': 'drop', 'id': d.id, 'x': d.x, 'y': d.y, 'iid': iid, 'cnt': cnt})
        return d

    def _add_chat(self, text):
        self.chat_log.append((text, 60 * 8))
        if len(self.chat_log) > 8:
            self.chat_log = self.chat_log[-8:]

    # ==================== ДОСТИЖЕНИЯ ====================
    def unlock(self, key):
        """Открыть достижение (с тостом и звуком)."""
        if key is None or key in self.achieved:
            return
        a = ACH_BY_KEY.get(key)
        if not a:
            return
        self.achieved.add(key)
        self.ach_popup = (a['name'], a['desc'])
        self.ach_timer = 360
        sounds.play('ach')
        try: self._add_chat(f"* Достижение: {a['name']}")
        except Exception: pass

    def _default_walls(self):
        """Запасной фон-стены, если данных нет (старый сейв / отсутствие в сети)."""
        walls = [[WALL_NONE] * WORLD_H for _ in range(WORLD_W)]
        hell_top = WORLD_H - 20
        for x in range(WORLD_W):
            s = self.sy[x] if x < len(self.sy) else WORLD_H // 3
            for y in range(WORLD_H):
                if y > s:
                    if y >= hell_top: walls[x][y] = WALL_HELL
                    elif y < s + 6: walls[x][y] = WALL_DIRT
                    else: walls[x][y] = WALL_STONE
        return walls

    # ==================== СЕТЬ: список игроков / PvP ====================
    def _net_player_list(self):
        """Все удалённые игроки для отрисовки/списка."""
        out = []
        if self.net.mode == 'host':
            for cid, e in self.net.clients.items():
                if not e.get('alive'): continue
                out.append({'id': cid, 'nick': e.get('nick', '?'),
                            'x': e.get('x', 0), 'y': e.get('y', 0),
                            'hp': e.get('hp', 100), 'pvp': e.get('pvp', False),
                            'kills': e.get('kills', 0), 'ping': e.get('ping', 0),
                            'host': False})
        elif self.net.mode == 'client':
            for pid, p in self.net.players.items():
                if pid == self.net.my_id: continue
                out.append(dict(p, id=pid))
        return out

    def _pvp_attack(self, target_id, dmg):
        """Локальный игрок атакует удалённого в PvP."""
        if not self.pvp or not self.net.mode:
            return
        if self.net.mode == 'host':
            if target_id == 1:
                self.pending_pvp_attacker = 1
                self.player.take_damage(dmg)
            else:
                victim = self.net.clients.get(target_id)
                if victim and victim.get('pvp'):
                    self.net._send_to(target_id, {'t': 'pvp_damage', 'dmg': dmg,
                                                  'nick': self.net.nickname, 'by': 1})
        elif self.net.mode == 'client' and self.net.connected:
            self.net.send({'t': 'pvp_hit', 'target': target_id, 'dmg': dmg})

    def _register_frag(self, killer_id):
        """Зафиксировать PvP-фраг (жертва сама сообщила о смерти)."""
        try:
            if self.net.mode == 'host':
                if killer_id == 1:
                    self.pvp_kills += 1
                    self.unlock('pvp_win')
                    self._add_chat("* Вы победили в PvP-дуэли!")
                else:
                    e = self.net.clients.get(killer_id)
                    if e:
                        e['kills'] = e.get('kills', 0) + 1
                        self.net._bcast({'t': 'frag', 'killer': killer_id, 'nick': e.get('nick', '?')})
                        self._add_chat(f"* {e.get('nick', '?')} победил в PvP!")
            elif self.net.mode == 'client' and self.net.connected:
                self.net.send({'t': 'pvp_frag', 'killer': killer_id})
        except Exception:
            pass

    def _chat_command(self, text):
        parts = text.split()
        c0 = parts[0].lower() if parts else ''
        if c0 == '/pvp':
            self.pvp = not self.pvp
            set_msg(f"PvP {'ВКЛЮЧЁН' if self.pvp else 'ВЫКЛЮЧЕН'}")
            if self.net.mode == 'host':
                self.net._bcast({'t': 'pvp', 'id': 1, 'flag': self.pvp})
            elif self.net.mode == 'client' and self.net.connected:
                self.net.send({'t': 'pvp', 'flag': self.pvp})
        elif c0 == '/list':
            self._add_chat(f"* Вы: {self.net.nickname} (PvP {'вкл' if self.pvp else 'выкл'}, "
                           f"фраги {self.pvp_kills}, пинг {self.net.ping_ms}ms)")
            for p in self._net_player_list():
                tag = ' [хост]' if p.get('host') else ''
                self._add_chat(f"* {p.get('nick', '?')}{tag} (PvP {'вкл' if p.get('pvp') else 'выкл'}, "
                               f"фраги {p.get('kills', 0)}, пинг {p.get('ping', 0)}ms)")
        elif c0 == '/kick' and self.net.mode == 'host':
            nick = parts[1] if len(parts) > 1 else ''
            found = None
            for cid, e in self.net.clients.items():
                if e.get('nick', '').lower() == nick.lower():
                    found = cid; break
            if found is None:
                set_msg("Игрок с таким ником не найден")
            else:
                self.net.kick(found)
                set_msg(f"Кикнут: {nick}")
        elif c0 == '/help':
            self._add_chat("* Команды: /pvp, /list, /kick <ник> (хост)")
        else:
            set_msg("Неизвестная команда. /help")

    # ==================== СИНХРОНИЗАЦИЯ СУНДУКОВ ====================
    def _sync_chest(self, tx, ty):
        """Разослать полное содержимое сундука (после любого изменения)."""
        try:
            if not self.net.mode or not self.net.connected:
                return
            key = (tx, ty)
            if key not in self.chests:
                return
            items = dict(self.chests[key])
            msg = {'t': 'chest_set', 'tx': tx, 'ty': ty, 'items': items}
            if self.net.mode == 'host':
                self.net._bcast(msg)
            else:
                self.net.send(msg)
        except Exception:
            pass

    def _on_chest_set(self, tx, ty, items, sender=None):
        """Применить присланное содержимое сундука (на месте — UI держит ссылку)."""
        key = (tx, ty)
        d = self.chests.get(key)
        if d is None:
            d = {}
            self.chests[key] = d
        d.clear()
        d.update(items)
        if self.net.mode == 'host':
            self.net._bcast({'t': 'chest_set', 'tx': tx, 'ty': ty, 'items': items},
                            exclude=sender)

    def _on_chest_del(self, tx, ty, sender=None):
        """Сундук уничтожен у кого-то — убрать везде."""
        key = (tx, ty)
        self.chests.pop(key, None)
        if self.chest_ui is not None:
            if (int(self.chest_ui.x // TILE), int(self.chest_ui.y // TILE)) == key:
                self.chest_ui = None
        if self.net.mode == 'host':
            self.net._bcast({'t': 'chest_del', 'tx': tx, 'ty': ty}, exclude=sender)

    def _process_net(self):
        if not self.net.mode:
            return
        for sender, msg in self.net.poll():
            t = msg.get('t')
            if t == 'world' and self.is_client:
                global WORLD_W, WORLD_H
                ws = msg.get('world_size', 'medium')
                WORLD_W, WORLD_H = WORLD_SIZES.get(ws, (500, 250))
                self.world_size = ws
                _block_cache.clear()
                self.world = msg['world']
                self.sy = msg['sy']
                self.biome = msg['biome']
                self.walls = msg.get('walls') or self._default_walls()
                self.hardmode = msg.get('hardmode', False)
                self.time = msg.get('time', 0)
                self.pvp = bool(msg.get('pvp', False))
                self.player = Player()
                self.player.x = msg.get('px', WORLD_W * TILE // 2) + 64
                self.player.y = msg.get('py', 0)
                self.player.respawn_x = self.player.x
                self.player.respawn_y = self.player.y
                global inv
                inv = Inventory(50)
                inv.add(WOOD_PICK, 1); inv.add(WOOD_SWORD, 1)
                inv.add(TORCH, 15); inv.add(HEALTH_POTION, 3); inv.add(PLANKS, 20)
                self.enemies = []; self.projectiles = []; self.particles = []; self.floats = []
                self.chests = {}
                for k, v in msg.get('chests', {}).items():
                    try:
                        cxx, cyy = map(int, k.split(','))
                        self.chests[(cxx, cyy)] = v
                    except Exception:
                        pass
                self.boss = None; self.world_drops = []
                for dd in msg.get('drops', []):
                    self.world_drops.append(WorldDrop(dd['x'], dd['y'], dd['iid'], dd.get('cnt', 1), dd.get('id')))
                self._init_water(); self._init_lava()
                self.light_dirty = True
                self.net.players = {1: {'nick': msg.get('nick', 'Хост'), 'x': msg.get('px', 0),
                                        'y': msg.get('py', 0), 'hp': 100, 'pvp': False,
                                        'kills': 0, 'ping': 0, 'host': True}}
                set_msg("Мир получен! Добро пожаловать")
                self._add_chat(f"* Подключено к {msg.get('nick', 'Хост')}")
                self.unlock('multiplayer')
            elif t == 'welcome' and self.is_client:
                self.net.my_id = msg.get('id', 2)
                self.net.players = {1: {'nick': msg.get('nick', 'Хост'), 'x': 0, 'y': 0, 'hp': 100,
                                        'pvp': bool(msg.get('pvp', False)), 'kills': 0, 'ping': 0,
                                        'host': True}}
            elif t == 'full' and self.is_client:
                self.net.stop()
                self.is_client = False
                self.state = 'multiplayer'
                self.net.status = 'Сервер полон (лимит игроков)'
                set_msg("Сервер полон!")
            elif t == 'kick' and self.is_client:
                self.net.stop()
                self.is_client = False
                self.state = 'multiplayer'
                self.net.status = 'Вас кикнули с сервера'
                set_msg("Вас кикнули с сервера!")
            elif t == 'hello':
                if self.net.mode == 'host':
                    entry = self.net.clients.get(sender)
                    if entry:
                        entry['nick'] = msg.get('nick', 'Игрок')
                        self._add_chat(f"* {entry['nick']} присоединился!")
                        self.net._bcast({'t': 'join', 'id': sender, 'nick': entry['nick']}, exclude=sender)
            elif t == 'join' and self.is_client:
                pid = msg.get('id')
                if pid is not None:
                    self.net.players[pid] = {'nick': msg.get('nick', 'Игрок'), 'x': 0, 'y': 0, 'hp': 100,
                                             'pvp': False, 'kills': 0, 'ping': 0, 'host': pid == 1}
            elif t == 'leave':
                pid = msg.get('id')
                if self.net.mode == 'client' and pid is not None:
                    p = self.net.players.pop(pid, None)
                    if p:
                        self._add_chat(f"* {p.get('nick', '?')} покинул игру")
            elif t == 'players':
                # полная сводка игроков от хоста
                if self.net.mode == 'client':
                    lst = msg.get('list', [])
                    ids = {pd.get('id') for pd in lst}
                    for pd in lst:
                        pid = pd.get('id')
                        if pid is None or pid == self.net.my_id:
                            continue
                        p = self.net.players.setdefault(pid, {'x': 0, 'y': 0})
                        p.update({'nick': pd.get('nick', '?'), 'hp': pd.get('hp', 100),
                                  'pvp': pd.get('pvp', False), 'kills': pd.get('kills', 0),
                                  'ping': pd.get('ping', 0), 'host': pid == 1})
                    for pid in list(self.net.players.keys()):
                        if pid not in ids:
                            self.net.players.pop(pid, None)
            elif t == 'player':
                pid = msg.get('id')
                if self.net.mode == 'host':
                    entry = self.net.clients.get(sender)
                    if entry:
                        entry['x'] = msg.get('x', 0); entry['y'] = msg.get('y', 0)
                        entry['hp'] = msg.get('hp', 100); entry['facing'] = msg.get('facing', 1)
                        entry['pvp'] = msg.get('pvp', entry.get('pvp', False))
                        entry['kills'] = msg.get('kills', entry.get('kills', 0))
                        entry['ping'] = msg.get('ping', entry.get('ping', 0))
                    relay = dict(msg)
                    relay['id'] = sender
                    self.net._bcast(relay, exclude=sender)
                elif self.is_client:
                    if pid is None or pid == self.net.my_id:
                        continue
                    p = self.net.players.setdefault(pid, {'nick': 'Игрок', 'x': 0, 'y': 0, 'hp': 100,
                                                          'pvp': False, 'kills': 0, 'ping': 0,
                                                          'host': pid == 1})
                    p.update({'x': msg.get('x', 0), 'y': msg.get('y', 0), 'hp': msg.get('hp', 100),
                              'vx': msg.get('vx', 0), 'vy': msg.get('vy', 0)})
                    if 'pvp' in msg: p['pvp'] = msg['pvp']
                    if 'kills' in msg: p['kills'] = msg['kills']
                    if 'ping' in msg: p['ping'] = msg['ping']
                    if msg.get('nick'): p['nick'] = msg['nick']
            elif t == 'pvp':
                pid = msg.get('id'); flag = bool(msg.get('flag', False))
                if self.net.mode == 'host':
                    entry = self.net.clients.get(sender)
                    if entry: entry['pvp'] = flag
                    self.net._bcast({'t': 'pvp', 'id': sender, 'flag': flag}, exclude=sender)
                elif self.is_client and pid is not None:
                    p = self.net.players.setdefault(pid, {'nick': 'Игрок', 'x': 0, 'y': 0, 'hp': 100,
                                                          'pvp': flag, 'kills': 0, 'ping': 0,
                                                          'host': pid == 1})
                    p['pvp'] = flag
                    if pid == 1:
                        self._add_chat(f"* Хост {'включил' if flag else 'выключил'} PvP")
            elif t == 'block':
                tx, ty, bid = msg.get('tx'), msg.get('ty'), msg.get('b')
                if tx is None or ty is None: continue
                if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                    self.world[tx][ty] = bid
                    self.light_dirty = True
                    if bid == AIR:
                        self.water_cells.add((tx, ty)); self.lava_cells.add((tx, ty))
                    elif bid == WATER:
                        self.water_level[tx][ty] = 8; self.water_cells.add((tx, ty))
                    elif bid == LAVA:
                        self.lava_level[tx][ty] = 8; self.lava_cells.add((tx, ty))
                    if self.net.mode == 'host':
                        self.net._bcast({'t': 'block', 'tx': tx, 'ty': ty, 'b': bid}, exclude=sender)
            elif t == 'ents' and self.is_client:
                # синхронизация врагов с хоста
                by_nid = {e.nid: e for e in self.enemies}
                seen = set()
                new_list = []
                for ed in msg.get('enemies', []):
                    nid = ed['nid']
                    seen.add(nid)
                    if nid in by_nid:
                        e = by_nid[nid]
                        e.x, e.y = ed['x'], ed['y']
                        e.hp, e.maxhp = ed['hp'], ed['maxhp']
                        e.vx, e.vy = ed.get('vx', 0), ed.get('vy', 0)
                        new_list.append(e)
                    else:
                        e = Enemy(ed['x'], ed['y'], ed['kind'], nid=nid)
                        e.hp = ed['hp']; e.maxhp = ed['maxhp']
                        new_list.append(e)
                self.enemies = new_list
                bd = msg.get('boss')
                if bd:
                    if not self.boss or self.boss.kind != bd['kind']:
                        self.boss = Boss(bd['x'], bd['y'], bd['kind'])
                    self.boss.x, self.boss.y = bd['x'], bd['y']
                    self.boss.hp, self.boss.maxhp = bd['hp'], bd['maxhp']
                    if bd.get('segs'):
                        self.boss.segs = [list(sg) for sg in bd['segs']]
                        self.boss.target_angle = math.atan2(
                            self.boss.segs[0][1] - self.boss.segs[min(1, len(self.boss.segs)-1)][1],
                            self.boss.segs[0][0] - self.boss.segs[min(1, len(self.boss.segs)-1)][0])
                else:
                    self.boss = None
                # дропы
                have = {d.id: d for d in self.world_drops}
                new_drops = []
                for dd in msg.get('drops', []):
                    if dd['id'] in have:
                        d = have[dd['id']]
                        d.x, d.y = dd['x'], dd['y']
                        new_drops.append(d)
                    else:
                        new_drops.append(WorldDrop(dd['x'], dd['y'], dd['iid'], dd.get('cnt', 1), dd['id']))
                self.world_drops = new_drops
            elif t == 'hit' and self.net.mode == 'host':
                # клиент нанёс урон
                nid, dmg = msg.get('nid'), msg.get('dmg', 0)
                for e in self.enemies:
                    if e.nid == nid:
                        e.take_damage(dmg, (msg.get('kbx', 0), msg.get('kby', -2)))
                        break
                if msg.get('boss') and self.boss:
                    self.boss.take_damage(dmg)
            elif t == 'chest_loot' and self.net.mode == 'host':
                # клиент разбил сундук — выдаём лут именно ему
                key = (msg.get('tx'), msg.get('ty'))
                if key in self.chests:
                    for iid, cnt in self.chests[key].items():
                        self.net._send_to(sender, {'t': 'grant', 'iid': iid, 'cnt': cnt})
                    del self.chests[key]
                    self.net._bcast({'t': 'chest_del', 'tx': msg.get('tx'), 'ty': msg.get('ty')},
                                    exclude=sender)
            elif t == 'chest_set':
                self._on_chest_set(msg.get('tx'), msg.get('ty'),
                                   msg.get('items', {}), sender=sender)
            elif t == 'chest_del':
                self._on_chest_del(msg.get('tx'), msg.get('ty'), sender=sender)
            elif t == 'drop':
                if not any(d.id == msg.get('id') for d in self.world_drops):
                    self.world_drops.append(WorldDrop(msg['x'], msg['y'], msg['iid'], msg.get('cnt', 1), msg.get('id')))
            elif t == 'drop_gone':
                self.world_drops = [d for d in self.world_drops if d.id != msg.get('id')]
            elif t == 'pickup' and self.net.mode == 'host':
                did = msg.get('id')
                for d in self.world_drops:
                    if d.id == did:
                        # выдать предмет клиенту через grant
                        self.net._send_to(sender, {'t': 'grant', 'iid': d.iid, 'cnt': d.cnt})
                        self.world_drops.remove(d)
                        self.net._bcast({'t': 'drop_gone', 'id': did})
                        break
            elif t == 'grant':
                inv.add(msg.get('iid'), msg.get('cnt', 1))
                sounds.play('craft')
                set_msg(f"+ {item_name(msg.get('iid'))}")
            elif t == 'chat':
                text = msg.get('text', '')
                self._add_chat(text)
                if self.net.mode == 'host':
                    self.net._bcast({'t': 'chat', 'text': text}, exclude=sender)
            elif t == 'pvp_hit' and self.net.mode == 'host':
                target = msg.get('target')
                dmg = int(msg.get('dmg', 0))
                att = self.net.clients.get(sender)
                att_nick = att['nick'] if att else 'Игрок'
                if target == 1:
                    if self.pvp:
                        self.pending_pvp_attacker = sender
                        self.player.take_damage(dmg)
                else:
                    victim = self.net.clients.get(target)
                    if victim and victim.get('pvp'):
                        self.net._send_to(target, {'t': 'pvp_damage', 'dmg': dmg,
                                                   'nick': att_nick, 'by': sender})
            elif t == 'pvp_damage' and self.is_client:
                dmg = int(msg.get('dmg', 0))
                self.pending_pvp_attacker = msg.get('by')
                add_float(self.player.x, self.player.y - 24,
                          f"{msg.get('nick', '?')} атакует!", RED)
                self.player.take_damage(dmg)
            elif t == 'pvp_frag' and self.net.mode == 'host':
                self._register_frag(msg.get('killer'))
            elif t == 'frag' and self.is_client:
                killer = msg.get('killer')
                if killer == self.net.my_id:
                    self.pvp_kills += 1
                    self.unlock('pvp_win')
                    self._add_chat("* Вы победили в PvP-дуэли!")
                else:
                    self._add_chat(f"* {msg.get('nick', '?')} победил в PvP!")
            elif t == 'ping':
                # ответить pong
                self.net.send({'t': 'pong', 'ts': msg.get('ts', 0)})
            elif t == 'pong':
                ts = msg.get('ts', 0)
                if ts:
                    self.net.ping_ms = int((time.time() - ts) * 1000)

    def _net_set_block(self, tx, ty, bid):
        """Применить блок локально и разослать."""
        if not (0 <= tx < WORLD_W and 0 <= ty < WORLD_H):
            return
        self.world[tx][ty] = bid
        self.light_dirty = True
        if self.net.mode and self.net.connected:
            self.net.send({'t': 'block', 'tx': tx, 'ty': ty, 'b': bid})

    def _net_hit_enemy(self, e, dmg, kb=(0, 0)):
        if self.is_client and self.net.connected:
            self.net.send({'t': 'hit', 'nid': e.nid, 'dmg': dmg, 'kbx': kb[0], 'kby': kb[1]})
            e.hit_timer = 8  # визуальный фидбек
        else:
            dead = e.take_damage(dmg, kb)
            return dead
        return False

    def _net_hit_boss(self, dmg):
        if not self.boss:
            return
        if self.is_client and self.net.connected:
            self.net.send({'t': 'hit', 'boss': True, 'dmg': dmg})
            self.boss.hit_timer = 8
        else:
            self.boss.take_damage(dmg)

    def _player_biome_key(self):
        tx = int(self.player.x // TILE)
        ty = int(self.player.y // TILE)
        if not (0 <= tx < WORLD_W):
            return 'forest'
        surface = self.sy[tx] if tx < len(self.sy) else WORLD_H // 3
        if ty >= int(WORLD_H * 0.88):  # ад — нижние слои (WORLD_H-20 и глубже)
            return 'hell'
        if ty > surface + 12:
            return 'underground'
        b = self.biome[tx] if tx < len(self.biome) else 'forest'
        return b if b else 'forest'

    def _update_tutorial(self):
        """Обучающие подсказки: шаг выполняется по действию игрока или перескакивается по таймауту."""
        if not getattr(self, 'tut_active', False):
            return
        self.tut_timer += 1
        # накопление пройденной дистанции для первого шага
        self.tut_moved += abs(self.player.x - getattr(self, 'tut_px', self.player.x))
        self.tut_px = self.player.x
        if self.tut_base is None:
            self.tut_base = {'mined': self.stats['mined'], 'placed': self.stats['placed'],
                             'crafted': self.stats['crafted']}
        if self.tut_step >= len(TUTORIAL_STEPS):
            self._tut_finish()
            return
        text, cond, timeout = TUTORIAL_STEPS[self.tut_step]
        done = False
        if cond == 'move':
            done = self.tut_moved >= 3 * TILE
        elif cond == 'mine':
            done = self.stats['mined'] > self.tut_base['mined']
        elif cond == 'place':
            done = self.stats['placed'] > self.tut_base['placed']
        elif cond == 'inv':
            done = self.tut_inv_open
        elif cond == 'craft':
            done = self.stats['crafted'] > self.tut_base['crafted']
        elif cond == 'torch':
            done = self.tut_torch
        else:  # финальный шаг — только по таймауту
            done = False
        if done or self.tut_timer >= timeout:
            self.tut_step += 1
            self.tut_timer = 0
            self.tut_base = {'mined': self.stats['mined'], 'placed': self.stats['placed'],
                             'crafted': self.stats['crafted']}
            if self.tut_step >= len(TUTORIAL_STEPS):
                self._tut_finish()

    def _tut_finish(self):
        self.tut_active = False
        if not settings.tutorial_done:
            settings.tutorial_done = True
            settings.save()

    def _update_tutorial_draw(self):
        """Плашка с подсказкой внизу экрана (в draw())."""
        if not getattr(self, 'tut_active', False) or self.tut_step >= len(TUTORIAL_STEPS):
            return
        text, cond, timeout = TUTORIAL_STEPS[self.tut_step]
        # плавное появление в первые полсекунды
        alpha = min(255, int(self.tut_timer * 8) + 40)
        label = self.font.render('Подсказка: ' + text, True, WHITE)
        w2 = label.get_width() + 36
        rect = pygame.Rect(WIDTH // 2 - w2 // 2, HEIGHT - 96, w2, 36)
        pygame.draw.rect(self.screen, (18, 22, 38), rect, border_radius=10)
        pygame.draw.rect(self.screen, (255, 215, 80), rect, 2, border_radius=10)
        label.set_alpha(alpha)
        self.screen.blit(label, (rect.x + 18, rect.y + 8))
        # точки-прогресс
        for i in range(len(TUTORIAL_STEPS)):
            col = (255, 215, 80) if i < self.tut_step else (90, 96, 120)
            if i == self.tut_step:
                col = (255, 240, 160)
            pygame.draw.circle(self.screen, col, (WIDTH // 2 - len(TUTORIAL_STEPS) * 8 + i * 16, rect.y - 10), 3)

    def _update_biome_music(self, is_night):
        try:
            key = self._player_biome_key()
            key = {'swamp': 'jungle'}.get(key, key)  # болото звучит как джунгли
            # приоритет: бой с боссом > кровавая луна > подземелье > биом
            if self.boss:
                key = 'boss'
            elif getattr(self, 'blood_moon', False):
                key = 'bloodmoon'
            else:
                tx = int(self.player.x // TILE)
                ty = int(self.player.y // TILE)
                walls_map = getattr(self, 'walls', None)
                if (walls_map and 0 <= tx < WORLD_W and 0 <= ty < WORLD_H
                        and walls_map[tx][ty] == WALL_DUNGEON):
                    key = 'dungeon'
            music.update(key, is_night=is_night)
        except Exception:
            pass

    def draw_minimap(self):
        """Постоянная миникарта (кэш, обновление раз в несколько кадров)."""
        mw, mh = 168, 112
        margin = 12
        mx0 = WIDTH - mw - margin
        my0 = margin + 36
        ptx = int(self.player.x // TILE)
        pty = int(self.player.y // TILE)
        view_w, view_h = 90, 60
        x0 = max(0, ptx - view_w // 2)
        y0 = max(0, pty - view_h // 2)
        x1 = min(WORLD_W, x0 + view_w)
        y1 = min(WORLD_H, y0 + view_h)
        if x1 - x0 < view_w: x0 = max(0, x1 - view_w)
        if y1 - y0 < view_h: y0 = max(0, y1 - view_h)

        need = (
            not hasattr(self, '_minimap_surf')
            or self._minimap_tick % 8 == 0
            or abs(ptx - getattr(self, '_mm_ptx', 0)) > 4
            or abs(pty - getattr(self, '_mm_pty', 0)) > 4
        )
        self._minimap_tick = getattr(self, '_minimap_tick', 0) + 1
        if need:
            self._mm_ptx, self._mm_pty = ptx, pty
            surf = pygame.Surface((mw, mh))
            surf.fill((15, 18, 28))
            sx = mw / max(1, (x1 - x0))
            sy = mh / max(1, (y1 - y0))
            step = 2  # реже пиксели — быстрее
            for x in range(x0, x1, step):
                col_x = x
                for y in range(y0, y1, step):
                    b = self.world[x][y]
                    if b == AIR: continue
                    if b in (GRASS, JUNGLE_GRASS): col = (70, 170, 70)
                    elif b == DIRT: col = (120, 80, 50)
                    elif b == SAND: col = (220, 200, 140)
                    elif b == SNOW: col = (230, 235, 250)
                    elif b == STONE: col = (130, 130, 140)
                    elif b == WATER: col = (50, 100, 220)
                    elif b == LAVA: col = (255, 100, 20)
                    elif b == HELL_STONE: col = (100, 30, 30)
                    elif b in (WOOD, LEAVES): col = (50, 140, 50)
                    elif b == CRIMSON_STONE: col = (140, 40, 60)
                    elif b in (COPPER_ORE, IRON_ORE, GOLD_ORE, COAL, DIAMOND_ORE, RUBY_ORE, CRYSTAL_ORE,
                               COBALT_ORE, MYTHRIL_ORE, ADAMANTITE_ORE):
                        col = (220, 200, 80)
                    elif b == DUNGEON_BRICK:
                        col = (70, 80, 150)
                    else:
                        col = (90, 90, 100)
                    px = int((x - x0) * sx)
                    py = int((y - y0) * sy)
                    pygame.draw.rect(surf, col, (px, py, max(1, int(sx * step) + 1), max(1, int(sy * step) + 1)))
            self._minimap_surf = surf
            self._minimap_origin = (x0, y0, x1, y1)

        # рамка + кэш
        pygame.draw.rect(self.screen, (0, 0, 0), (mx0 - 2, my0 - 2, mw + 4, mh + 4))
        self.screen.blit(self._minimap_surf, (mx0, my0))
        pygame.draw.rect(self.screen, (100, 120, 160), (mx0 - 2, my0 - 2, mw + 4, mh + 4), 1)

        x0, y0, x1, y1 = self._minimap_origin
        sx = mw / max(1, (x1 - x0))
        sy = mh / max(1, (y1 - y0))
        ppx = mx0 + int((ptx - x0) * sx)
        ppy = my0 + int((pty - y0) * sy)
        pygame.draw.circle(self.screen, WHITE, (ppx, ppy), 3)
        pygame.draw.circle(self.screen, (40, 200, 255), (ppx, ppy), 2)
        for rp in self._net_player_list():
            rtx = int(rp.get('x', 0) // TILE)
            rty = int(rp.get('y', 0) // TILE)
            if x0 <= rtx < x1 and y0 <= rty < y1:
                col = (255, 120, 120) if rp.get('pvp') else (80, 180, 255)
                pygame.draw.circle(self.screen, col,
                    (mx0 + int((rtx - x0) * sx), my0 + int((rty - y0) * sy)), 3)
        if self.boss:
            btx = int(self.boss.x // TILE); bty = int(self.boss.y // TILE)
            if x0 <= btx < x1 and y0 <= bty < y1:
                pygame.draw.circle(self.screen, RED,
                    (mx0 + int((btx - x0) * sx), my0 + int((bty - y0) * sy)), 4)
        bkey = self._player_biome_key()
        names = {
            'forest': 'Лес', 'desert': 'Пустыня', 'snow': 'Снег', 'jungle': 'Джунгли',
            'crimson': 'Багрянец', 'underground': 'Пещеры', 'hell': 'Ад', 'night': 'Ночь',
            'swamp': 'Болото', 'dungeon': 'Подземелье', 'ocean': 'Океан',
        }
        label = self.font_s.render(names.get(bkey, bkey), True, (200, 210, 230))
        self.screen.blit(label, (mx0 + 4, my0 + mh - 14))

    def try_break(self):
        wx, wy = self.mouse_world
        tx, ty = int(wx//TILE), int(wy//TILE)
        if not (0 <= tx < WORLD_W and 0 <= ty < WORLD_H): return
        b = self.world[tx][ty]
        if b == AIR or b in (WATER, LAVA): return
        pcx = self.player.x + self.player.w/2; pcy = self.player.y + self.player.h/2
        if math.hypot(wx-pcx, wy-pcy) > REACH: return
        hard = BLOCKS[b]['hard']
        sel = inv.get_selected(); power = 1
        if sel and sel[0] in ITEMS and ITEMS[sel[0]].get('type') == 'pick': power = ITEMS[sel[0]]['power']
        key = (tx,ty)
        prog = self.break_progress.get(key, 0) + power
        need = hard * 20
        if prog >= need:
            drop = BLOCKS[b]['drop']
            if b == CRIMSON_HEART:
                # как багряные сердца/орбы в Террарии: внутри полезная награда
                ld = random.choice((HEALTH_POTION, MANA_POTION, GOLD_INGOT, IRON_INGOT))
                inv.add(ld, 2 if ld in (GOLD_INGOT, IRON_INGOT) else 1)
                set_msg("Багряное сердце разбито! Награда внутри")
            elif drop != AIR:
                inv.add(drop, 1)
            if drop == DIAMOND: self.unlock('diamond')
            if b == CHEST and (tx,ty) in self.chests:
                if self.is_client and self.net.connected:
                    # лут выдаёт хост, чтобы не было дублей
                    self.net.send({'t': 'chest_loot', 'tx': tx, 'ty': ty})
                else:
                    for iid, cnt in self.chests[(tx,ty)].items(): inv.add(iid, cnt)
                    if self.net.mode == 'host':
                        self.net._bcast({'t': 'chest_del', 'tx': tx, 'ty': ty})
                del self.chests[(tx,ty)]
            self._net_set_block(tx, ty, AIR)
            self.break_progress.pop(key, None)
            self.stats['mined'] += 1; sounds.play('break')
            for _ in range(5):
                self.particles.append(Particle(tx*TILE+TILE//2, ty*TILE+TILE//2,
                    random.uniform(-2,2), random.uniform(-3,0), item_color(drop), 60))
            for dx, dy in ((0,-1),(0,1),(-1,0),(1,0),(0,0)):
                nx, ny = tx+dx, ty+dy
                if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                    self.water_cells.add((nx, ny))
                    self.lava_cells.add((nx, ny))
        else:
            self.break_progress[key] = prog

    def try_place(self):
        wx, wy = self.mouse_world
        tx, ty = int(wx//TILE), int(wy//TILE)
        if not (0 <= tx < WORLD_W and 0 <= ty < WORLD_H): return
        b_here = self.world[tx][ty]
        if b_here != AIR and b_here != WATER: return
        pcx = self.player.x + self.player.w/2; pcy = self.player.y + self.player.h/2
        if math.hypot(wx-pcx, wy-pcy) > REACH: return
        sel = inv.get_selected()
        if not sel: return
        iid = sel[0]
        if not is_block(iid): return
        has_adj = False
        for dx,dy in ((0,1),(1,0),(-1,0),(0,-1)):
            nx,ny = tx+dx, ty+dy
            if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                nb = self.world[nx][ny]
                if nb != AIR and BLOCKS[nb].get('solid'): has_adj = True; break
        if not has_adj: return
        if pygame.Rect(tx*TILE, ty*TILE, TILE, TILE).colliderect(self.player.rect()): return
        self._net_set_block(tx, ty, iid)
        if b_here == WATER: self.water_level[tx][ty] = 0
        inv.consume_selected()
        self.stats['placed'] += 1; sounds.play('place')
        if iid == TORCH: self.tut_torch = True  # подсказка про факел выполнена
        for dx, dy in ((0,-1),(0,1),(-1,0),(1,0),(0,0)):
            nx, ny = tx+dx, ty+dy
            if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                self.water_cells.add((nx, ny))
                self.lava_cells.add((nx, ny))

    def use_selected(self):
        sel = inv.get_selected()
        if not sel: return
        iid, cnt = sel; info = ITEMS.get(iid, {}); t = info.get('type','')
        pcx = self.player.x + self.player.w/2; pcy = self.player.y + self.player.h/2
        if t == 'sword':
            if self.attack_cooldown > 0: return
            wx, wy = self.mouse_world
            ang = math.atan2(wy - pcy, wx - pcx)
            self.player.attack_angle = ang
            self.player.facing = 1 if math.cos(ang) >= 0 else -1
            self.player.attack_anim_max = 22
            self.player.attack_anim = 22
            self.attack_cooldown = 22
            sounds.play('swing')
            dmg = info['dmg']
            _, set_bonus = inv.get_set_bonus()
            if set_bonus and 'dmg_mult' in set_bonus: dmg = int(dmg * set_bonus['dmg_mult'])
            if 'strength' in self.player.buffs: dmg = int(dmg*1.3)
            if has_acc_effect('dmg'): dmg = int(dmg * 1.2)
            # урон в секторе удара (по направлению курсора)
            reach = TILE * 2.8
            for e in self.enemies:
                ecx = e.x + e.w/2; ecy = e.y + e.h/2
                dx, dy = ecx - pcx, ecy - pcy
                dist = math.hypot(dx, dy)
                if dist > reach or dist < 1: continue
                # угол к врагу vs угол удара
                eang = math.atan2(dy, dx)
                diff = abs((eang - ang + math.pi) % (2 * math.pi) - math.pi)
                if diff < 1.2:  # ~70 градусов сектор
                    self._net_hit_enemy(e, dmg, (math.cos(ang)*6, math.sin(ang)*4 - 2)); sounds.play('hit')
                    add_float(ecx, ecy-20, str(dmg), YELLOW)
            if self.boss:
                for bcx, bcy in self.boss.hit_points():
                    dx, dy = bcx - pcx, bcy - pcy
                    dist = math.hypot(dx, dy)
                    if dist >= TILE * 4.2: continue
                    eang = math.atan2(dy, dx)
                    diff = abs((eang - ang + math.pi) % (2 * math.pi) - math.pi)
                    if diff < 1.4:
                        self._net_hit_boss(dmg); sounds.play('hit')
                        break
            # PvP: удар мечом по другим игрокам
            if self.pvp and self.net.mode:
                for rp in self._net_player_list():
                    if not rp.get('pvp'):
                        continue
                    rcx = rp['x'] + 10; rcy = rp['y'] + 22
                    dx2, dy2 = rcx - pcx, rcy - pcy
                    dist2 = math.hypot(dx2, dy2)
                    if dist2 > reach or dist2 < 1: continue
                    eang2 = math.atan2(dy2, dx2)
                    diff2 = abs((eang2 - ang + math.pi) % (2 * math.pi) - math.pi)
                    if diff2 < 1.2:
                        self._pvp_attack(rp['id'], dmg)
                        sounds.play('hit')
                        add_float(rcx, rcy - 30, str(dmg), RED)
        elif t == 'bow':
            is_creative = GAME is not None and getattr(GAME, 'mode', 'survival') == 'creative'
            if is_creative or inv.count(ARROW) > 0:
                # в креативе стрелы бесконечны и не тратятся
                if not is_creative: inv.remove(ARROW, 1)
                sounds.play('arrow')
                wx, wy = self.mouse_world; ang = math.atan2(wy-pcy, wx-pcx)
                self.projectiles.append(Projectile(pcx, pcy, math.cos(ang)*14, math.sin(ang)*14, info['dmg'], (200,200,100), 'player', 4, 90))
            else: set_msg("Нет стрел!")
        elif t == 'staff':
            if self.player.mana >= info['cost']:
                self.player.mana -= info['cost']; sounds.play('magic')
                wx, wy = self.mouse_world; ang = math.atan2(wy-pcy, wx-pcx)
                self.projectiles.append(Projectile(pcx, pcy, math.cos(ang)*10, math.sin(ang)*10, info['dmg'], (150,80,220), 'player', 6, 60))
            else: set_msg("Мало маны!")
        elif t == 'consumable':
            if 'heal' in info: self.player.heal(info['heal']); inv.consume_selected(); sounds.play('potion')
            elif 'mana' in info:
                self.player.mana = min(self.player.max_mana, self.player.mana + info['mana'])
                inv.consume_selected(); sounds.play('potion')
            elif 'buff' in info:
                self.player.buffs[info['buff']] = 600; inv.consume_selected(); sounds.play('potion')
        elif t == 'summon':
            if iid == EYE_SUMMON: self.spawn_boss('eye')
            elif iid == SKELETRON_SUMMON: self.spawn_boss('skeletron')
            elif iid == SLIME_CROWN: self.spawn_boss('slime_king')
            elif iid == WORM_SUMMON: self.spawn_boss('worm')
            elif iid == FLESH_DOLL:
                # Стенка Плоти призывается только в Аду (как в террарии)
                if self._player_biome_key() != 'hell':
                    set_msg("Стенка Плоти призывается только в Аду!")
                    return
                self.spawn_boss('wall')
            inv.consume_selected()
        elif t == 'pet':
            self.pet = Pet(self.player); inv.consume_selected(); set_msg("Питомец призван!")
        elif t == 'throwable' and iid == DYNAMITE:
            wx, wy = self.mouse_world
            self.projectiles.append(Projectile(pcx, pcy, (wx-pcx)*0.15, (wy-pcy)*0.15 - 5,
                info['dmg'], (200,50,50), 'player', 10, 60, gravity=0.3))
            inv.consume_selected()
        elif t == 'bucket':
            # ведро: черпаем жидкость или выливаем её
            wx, wy = self.mouse_world
            tx, ty = int(wx // TILE), int(wy // TILE)
            if not (0 <= tx < WORLD_W and 0 <= ty < WORLD_H): return
            if math.hypot(wx - pcx, wy - pcy) > REACH:
                set_msg("Слишком далеко"); return
            fill = info.get('fill')
            b = self.world[tx][ty]
            if fill is None:
                if b == WATER:
                    self._net_set_block(tx, ty, AIR)
                    self.water_level[tx][ty] = 0; self.water_cells.discard((tx, ty))
                    inv.consume_selected(); inv.add(WATER_BUCKET, 1)
                    sounds.play('place'); self.unlock('bucket')
                    set_msg("Зачерпнули воду")
                elif b == LAVA:
                    self._net_set_block(tx, ty, AIR)
                    self.lava_level[tx][ty] = 0; self.lava_cells.discard((tx, ty))
                    inv.consume_selected(); inv.add(LAVA_BUCKET, 1)
                    sounds.play('place'); self.unlock('bucket')
                    set_msg("Зачерпнули лаву")
                else:
                    set_msg("Здесь нечего черпать")
            else:
                if b not in (AIR, WATER, LAVA):
                    set_msg("Место занято!"); return
                new = WATER if fill == 'water' else LAVA
                self._net_set_block(tx, ty, new)
                if new == WATER:
                    self.water_level[tx][ty] = 8; self.water_cells.add((tx, ty))
                else:
                    self.lava_level[tx][ty] = 8; self.lava_cells.add((tx, ty))
                for ddx, ddy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                    nx, ny = tx + ddx, ty + ddy
                    if 0 <= nx < WORLD_W and 0 <= ny < WORLD_H:
                        self.water_cells.add((nx, ny)); self.lava_cells.add((nx, ny))
                inv.consume_selected(); inv.add(BUCKET, 1)
                sounds.play('place')
                set_msg("Вылили: " + ("вода" if fill == 'water' else "лава"))

    def spawn_boss(self, kind):
        if self.boss: return
        if kind == 'wall':
            # стенка приплывает сбоку (со стороны, где за спиной больше места)
            px = self.player.x + self.player.w/2
            sx = max(40, px - 700) if px > WORLD_W * TILE / 2 else min(WORLD_W*TILE - 130, px + 700)
            by = self.player.y + self.player.h/2 - 280  # 560/2 — вертикально по центру игрока
            self.boss = Boss(sx, by, kind)
        elif kind == 'worm':
            # червь выползает из-под земли позади игрока
            self.boss = Boss(self.player.x - 350, self.player.y + 120, kind)
        else:
            self.boss = Boss(self.player.x + 400, self.player.y - 300, kind)
        sounds.play('boss_spawn'); self.boss_intro_timer = 360
        set_msg(f"{self.boss.name} пробуждается!")

    def nearby_station(self):
        pcx = self.player.x + self.player.w/2; pcy = self.player.y + self.player.h/2
        r = int(REACH // TILE); px, py = int(pcx//TILE), int(pcy//TILE)
        for dy in range(-r, r+1):
            for dx in range(-r, r+1):
                tx, ty = px+dx, py+dy
                if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                    b = self.world[tx][ty]
                    if b == WORKBENCH: return 'workbench'
                    if b == FURNACE: return 'furnace'
                    if b == ANVIL: return 'anvil'
        return None

    def can_craft(self, recipe):
        for iid, cnt in recipe['in']:
            if inv.count(iid) < cnt: return False
        station = recipe.get('station')
        if station and self.nearby_station() != station: return False
        return True

    def do_craft(self, recipe):
        if not self.can_craft(recipe): return False
        for iid, cnt in recipe['in']: inv.remove(iid, cnt)
        out_id, out_cnt = recipe['out']
        inv.add(out_id, out_cnt)
        self.stats['crafted'] += 1; sounds.play('craft')
        add_float(self.player.x, self.player.y-50, f"+{item_name(out_id)}", GREEN)
        if self.stats['crafted'] >= 20: self.unlock('crafter')
        return True

    def save(self, silent=False):
        fpath = SLOT_FILES[self.current_slot] if self.current_slot is not None else SAVE_FILE
        data = {'world_size': self.world_size,
            'mode': getattr(self, 'mode', 'survival'),
            'player': {'x':self.player.x,'y':self.player.y,'hp':self.player.hp,
                       'maxhp':self.player.maxhp,'mana':self.player.mana,
                       'max_mana':self.player.max_mana,'level':self.player.level,
                       'xp':self.player.xp,'xp_to_next':self.player.xp_to_next,
                       'respawn_x':self.player.respawn_x, 'respawn_y':self.player.respawn_y},
            'inv_slots': inv.slots, 'armor': inv.armor, 'accessories': inv.accessories,
            'stats': self.stats, 'achieved': list(self.achieved), 'time': self.time,
            'days_played': getattr(self, 'days_played', 1),
            'world': self.world, 'sy': self.sy, 'biome': self.biome,
            'hardmode': self.hardmode, 'water_level': self.water_level,
            'lava_level': self.lava_level,
            'walls': getattr(self, 'walls', None),
            'pvp_kills': getattr(self, 'pvp_kills', 0),
            'chests': {f"{k[0]},{k[1]}": v for k, v in self.chests.items()},
            'structure_chests': [[k[0], k[1]] for k in getattr(self, 'structure_chests', ())],
            'meteor_done': getattr(self, 'meteor_done', False)}
        # Атомарное сохранение: сначала во временный файл, потом rename.
        # Сейвы сжимаются zlib (~в 8-15 раз меньше, чем чистый json).
        tmp_path = fpath + '.tmp'
        try:
            raw = zlib.compress(json.dumps(data, separators=(',', ':')).encode('utf-8'), 6)
            with open(tmp_path, 'wb') as f:
                f.write(raw)
            os.replace(tmp_path, fpath)  # atomic на большинстве ОС
            # рекорды обновляются при каждом сохранении; «облако»-копия — раз в 5 автосейвов
            leaderboard_update(self)
            self._backup_counter = getattr(self, '_backup_counter', 0) + 1
            if not silent or self._backup_counter % 5 == 0:
                backup_world(fpath)
            if not silent:
                set_msg("Игра сохранена!")
        except Exception as e:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            if not silent:
                set_msg(f"Ошибка сохранения: {e}")

    def load(self, slot=None):
        if slot is not None:
            fpath = SLOT_FILES[slot]
        elif self.current_slot is not None:
            fpath = SLOT_FILES[self.current_slot]
        else:
            fpath = SAVE_FILE
        if not os.path.exists(fpath):
            # попытка восстановить из .tmp после краша
            tmp = fpath + '.tmp'
            if os.path.exists(tmp):
                try:
                    os.replace(tmp, fpath)
                except Exception:
                    set_msg("Сохранение не найдено!"); return
            else:
                set_msg("Сохранение не найдено!"); return
        try:
            global WORLD_W, WORLD_H
            data = _read_save_file(fpath)
            if data is None:
                raise ValueError('файл не читается')
        except Exception:
            # повреждённый файл — пробуем .tmp, потом свежий бэкап из «облака»
            tmp = fpath + '.tmp'
            data = None
            if os.path.exists(tmp):
                data = _read_save_file(tmp)
                if data is not None:
                    try: os.replace(tmp, fpath)
                    except Exception: pass
            if data is None:
                bpath = newest_backup(fpath)
                if bpath:
                    data = _read_save_file(bpath)
                    if data is not None:
                        set_msg("Восстановлено из облачной копии")
                        try:
                            with open(fpath, 'wb') as fw:
                                with open(bpath, 'rb') as fr:
                                    fw.write(fr.read())
                        except Exception: pass
            if data is None:
                set_msg("Файл сохранения повреждён!"); return
        try:
            ws = data.get('world_size', 'medium')
            WORLD_W, WORLD_H = WORLD_SIZES.get(ws, (500, 250))
            self.world_size = ws
            self.mode = data.get('mode', 'survival')  # старые сейвы — выживание
            self.creative_tab = 0; self.creative_scroll = 0; self._creative_ui = None
            _block_cache.clear()
            self.world = data['world']; self.sy = data['sy']; self.biome = data['biome']
            self.walls = data.get('walls')
            if not self.walls or len(self.walls) != WORLD_W:
                self.walls = self._default_walls()  # старый сейв без фона
            p = data['player']
            self.player = Player()
            self.player.x = p['x']; self.player.y = p['y']
            self.player.hp = p['hp']; self.player.maxhp = p['maxhp']
            self.player.mana = p['mana']; self.player.max_mana = p['max_mana']
            self.player.level = p['level']; self.player.xp = p['xp']
            self.player.xp_to_next = p['xp_to_next']
            self.player.respawn_x = p.get('respawn_x', p['x'])
            self.player.respawn_y = p.get('respawn_y', p['y'])
            global inv
            inv = Inventory(50)
            inv.slots = [tuple(s) if s else None for s in data['inv_slots']]
            inv.armor = data['armor']; inv.accessories = data['accessories']
            self.stats = data['stats']; self.achieved = set(data['achieved'])
            self.pvp_kills = data.get('pvp_kills', 0)
            self.time = data['time']; self.hardmode = data.get('hardmode', False)
            self.days_played = data.get('days_played', 1)
            self.chests = {}
            for k, v in data.get('chests', {}).items():
                tx, ty = map(int, k.split(','))
                self.chests[(tx, ty)] = v
            self.meteor_done = data.get('meteor_done', False); self.meteors = []
            self.structure_chests = {tuple(c) for c in data.get('structure_chests', [])}
            self.enemies = []; self.projectiles = []; self.particles = []
            self._init_water()
            if 'water_level' in data:
                wl = data['water_level']
                for x in range(WORLD_W):
                    for y in range(WORLD_H):
                        lvl = wl[x][y] if x < len(wl) and y < len(wl[x]) else 0
                        self.water_level[x][y] = lvl
                        if lvl > 0: self.world[x][y] = WATER; self.water_cells.add((x, y))
            self._init_lava()
            if 'lava_level' in data:
                ll = data['lava_level']
                for x in range(WORLD_W):
                    for y in range(WORLD_H):
                        lv = ll[x][y] if x < len(ll) and y < len(ll[x]) else 0
                        self.lava_level[x][y] = lv
                        if lv > 0: self.world[x][y] = LAVA; self.lava_cells.add((x, y))
            self.light_dirty = True
            set_msg("Игра загружена!")
        except Exception as e:
            set_msg(f"Ошибка: {e}")

    def _delete_slot(self, idx):
        if idx is None or idx >= 3:
            return
        path = SLOT_FILES[idx]
        if os.path.exists(path):
            try:
                os.remove(path)
                set_msg(f"Слот {idx+1} удалён")
            except Exception as ex:
                set_msg(f"Не удалось удалить: {ex}")
        self.confirm_delete_slot = None

    def _handle_slot_event(self, e):
        # подтверждение удаления
        if self.confirm_delete_slot is not None:
            if e.type == pygame.KEYDOWN:
                if e.key in (pygame.K_RETURN, pygame.K_y):
                    self._delete_slot(self.confirm_delete_slot)
                elif e.key in (pygame.K_ESCAPE, pygame.K_n):
                    self.confirm_delete_slot = None
            elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
                mx, my = e.pos
                yes = pygame.Rect(WIDTH//2 - 160, 420, 140, 48)
                no = pygame.Rect(WIDTH//2 + 20, 420, 140, 48)
                if yes.collidepoint(mx, my):
                    self._delete_slot(self.confirm_delete_slot)
                elif no.collidepoint(mx, my):
                    self.confirm_delete_slot = None
            return
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.slot_selection = (self.slot_selection - 1) % 4
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.slot_selection = (self.slot_selection + 1) % 4
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                self._slot_activate(self.slot_selection)
            elif e.key == pygame.K_ESCAPE:
                self.state = 'menu'
            elif e.key in (pygame.K_DELETE, pygame.K_BACKSPACE):
                if self.slot_selection < 3 and os.path.exists(SLOT_FILES[self.slot_selection]):
                    self.confirm_delete_slot = self.slot_selection
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(4):
                y = 260 + i * 90
                row = pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60)
                del_btn = pygame.Rect(WIDTH//2 + 170, y - 10, 70, 36)
                if i < 3 and os.path.exists(SLOT_FILES[i]) and del_btn.collidepoint(mx, my):
                    self.slot_selection = i
                    self.confirm_delete_slot = i
                    break
                if row.collidepoint(mx, my):
                    self.slot_selection = i
                    self._slot_activate(i)
                    break
        elif e.type == pygame.MOUSEMOTION:
            mx, my = e.pos
            for i in range(4):
                y = 260 + i * 90
                if pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60).collidepoint(mx, my):
                    self.slot_selection = i
                    break

    def _slot_activate(self, i):
        if i == 3: self.state = 'menu'; return
        self.current_slot = i
        if os.path.exists(SLOT_FILES[i]):
            self.load(slot=i)
            self.state = 'play'
        else:
            self.state = 'size_select'
            self.size_selection = 1

    def draw_slot_menu(self):
        self.screen.fill((15, 15, 35))
        for i in range(0, HEIGHT, 4):
            a = 30 + int(20 * math.sin((i + pygame.time.get_ticks()*0.001) * 0.02))
            pygame.draw.line(self.screen, (a, a, a+30), (0, i), (WIDTH, i))
        title = self.font_menu.render("ВЫБЕРИТЕ СЛОТ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 80))
        hint0 = self.font_s.render("Delete / кнопка «Удал.» — удалить мир", True, (180, 180, 200))
        self.screen.blit(hint0, (WIDTH//2 - hint0.get_width()//2, 180))
        size_names = {'small':'Маленький','medium':'Средний','large':'Большой'}
        for i in range(4):
            y = 260 + i * 90
            rect = pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60)
            selected = (i == self.slot_selection)
            pygame.draw.rect(self.screen, (80, 140, 200) if selected else (40, 50, 80), rect, border_radius=8)
            pygame.draw.rect(self.screen, (120, 180, 240) if selected else (80, 80, 100), rect, 2, border_radius=8)
            if i == 3:
                label = "← Назад"; desc = ""
            else:
                label = self.slot_items[i]
                fpath = SLOT_FILES[i]
                if os.path.exists(fpath):
                    try:
                        d = _read_save_file(fpath)
                        ws = d.get('world_size', 'medium')
                        plevel = d.get('player', {}).get('level', 1)
                        desc = f"{size_names.get(ws, '?')} · LVL {plevel}"
                    except Exception:
                        desc = "Повреждён"
                else:
                    desc = "Пусто — новый мир"
            f = self.font_b.render(label, True, (255,255,255) if selected else (200,200,200))
            self.screen.blit(f, (rect.x + 30, rect.y + 10))
            if desc:
                f2 = self.font_s.render(desc, True, (200, 220, 255) if selected else (150, 150, 170))
                self.screen.blit(f2, (rect.x + 30, rect.y + 36))
            # кнопка удаления
            if i < 3 and os.path.exists(SLOT_FILES[i]):
                db = pygame.Rect(WIDTH//2 + 170, y - 10, 70, 36)
                pygame.draw.rect(self.screen, (160, 50, 50), db, border_radius=6)
                pygame.draw.rect(self.screen, (220, 100, 100), db, 1, border_radius=6)
                df = self.font_s.render("Удал.", True, WHITE)
                self.screen.blit(df, (db.centerx - df.get_width()//2, db.centery - df.get_height()//2))
        if self.confirm_delete_slot is not None:
            overlay = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
            overlay.fill((0, 0, 0, 180))
            self.screen.blit(overlay, (0, 0))
            box = pygame.Rect(WIDTH//2 - 220, 300, 440, 200)
            pygame.draw.rect(self.screen, (40, 30, 50), box, border_radius=10)
            pygame.draw.rect(self.screen, (200, 80, 80), box, 2, border_radius=10)
            msg = self.font_b.render(f"Удалить слот {self.confirm_delete_slot+1}?", True, WHITE)
            self.screen.blit(msg, (WIDTH//2 - msg.get_width()//2, 330))
            sub = self.font_s.render("Мир будет стёрт без восстановления", True, (200, 160, 160))
            self.screen.blit(sub, (WIDTH//2 - sub.get_width()//2, 380))
            yes = pygame.Rect(WIDTH//2 - 160, 420, 140, 48)
            no = pygame.Rect(WIDTH//2 + 20, 420, 140, 48)
            pygame.draw.rect(self.screen, (160, 50, 50), yes, border_radius=8)
            pygame.draw.rect(self.screen, (50, 100, 60), no, border_radius=8)
            yf = self.font.render("Удалить", True, WHITE)
            nf = self.font.render("Отмена", True, WHITE)
            self.screen.blit(yf, (yes.centerx - yf.get_width()//2, yes.centery - yf.get_height()//2))
            self.screen.blit(nf, (no.centerx - nf.get_width()//2, no.centery - nf.get_height()//2))
        hint = self.font_s.render("↑↓ выбор · Enter — играть · Del — удалить · Esc — назад", True, (160, 160, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 40))

    def _handle_size_event(self, e):
        n_sizes = len(self.size_items)
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.size_selection = (self.size_selection - 1) % n_sizes
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.size_selection = (self.size_selection + 1) % n_sizes
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                _, size_key, _ = self.size_items[self.size_selection]
                self.pending_size = size_key
                self.mode_selection = 0
                self.state = 'mode_select'
            elif e.key == pygame.K_ESCAPE:
                self.state = 'menu'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(n_sizes):
                y = 340 + i * 80
                if pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60).collidepoint(mx, my):
                    self.size_selection = i
                    _, size_key, _ = self.size_items[i]
                    self.pending_size = size_key
                    self.mode_selection = 0
                    self.state = 'mode_select'
                    break
        elif e.type == pygame.MOUSEMOTION:
            mx, my = e.pos
            for i in range(n_sizes):
                y = 340 + i * 80
                if pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60).collidepoint(mx, my):
                    self.size_selection = i
                    break

    def draw_size_menu(self):
        self.screen.fill((15, 15, 35))
        for i in range(0, HEIGHT, 4):
            a = 30 + int(20 * math.sin((i + pygame.time.get_ticks()*0.001) * 0.02))
            pygame.draw.line(self.screen, (a, a, a+30), (0, i), (WIDTH, i))
        title = self.font_menu.render("ВЫБЕРИТЕ РАЗМЕР МИРА", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 100))
        subtitle = self.font.render("Чем больше мир — тем больше ресурсов и времени", True, (180, 180, 200))
        self.screen.blit(subtitle, (WIDTH//2 - subtitle.get_width()//2, 200))
        for i, (name, key, desc) in enumerate(self.size_items):
            y = 340 + i * 80
            rect = pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60)
            selected = (i == self.size_selection)
            pygame.draw.rect(self.screen, (80, 140, 200) if selected else (40, 50, 80), rect, border_radius=8)
            pygame.draw.rect(self.screen, (120, 180, 240) if selected else (80, 80, 100), rect, 2, border_radius=8)
            f = self.font_b.render(name, True, (255, 255, 255) if selected else (200, 200, 200))
            self.screen.blit(f, (rect.x + 30, rect.y + 10))
            f2 = self.font_s.render(desc + " тайлов", True, (200, 220, 255) if selected else (150, 150, 170))
            self.screen.blit(f2, (rect.right - f2.get_width() - 30, rect.y + 22))
        hint = self.font_s.render("стрелки/W,S — выбор, Enter — начать, Esc — назад", True, (160, 160, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 40))

    def _handle_mode_event(self, e):
        n = len(self.mode_items)
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.mode_selection = (self.mode_selection - 1) % n
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.mode_selection = (self.mode_selection + 1) % n
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                _, mode_key, _ = self.mode_items[self.mode_selection]
                self.reset(self.pending_size or 'medium', mode_key)
                self.state = 'play'
            elif e.key == pygame.K_ESCAPE:
                self.state = 'size_select'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(n):
                y = 340 + i * 80
                if pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60).collidepoint(mx, my):
                    _, mode_key, _ = self.mode_items[i]
                    self.reset(self.pending_size or 'medium', mode_key)
                    self.state = 'play'
                    break
        elif e.type == pygame.MOUSEMOTION:
            mx, my = e.pos
            for i in range(n):
                y = 340 + i * 80
                if pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60).collidepoint(mx, my):
                    self.mode_selection = i
                    break

    def draw_mode_menu(self):
        self.screen.fill((15, 15, 35))
        for i in range(0, HEIGHT, 4):
            a = 30 + int(20 * math.sin((i + pygame.time.get_ticks()*0.001) * 0.02))
            pygame.draw.line(self.screen, (a, a, a+30), (0, i), (WIDTH, i))
        title = self.font_menu.render("ВЫБЕРИТЕ РЕЖИМ ИГРЫ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 100))
        subtitle = self.font.render("Креатив — это как в Майнкрафте: все предметы бесконечно", True, (180, 180, 200))
        self.screen.blit(subtitle, (WIDTH//2 - subtitle.get_width()//2, 200))
        for i, (name, key, desc) in enumerate(self.mode_items):
            y = 340 + i * 80
            rect = pygame.Rect(WIDTH//2 - 220, y - 25, 440, 60)
            selected = (i == self.mode_selection)
            pygame.draw.rect(self.screen, (80, 140, 200) if selected else (40, 50, 80), rect, border_radius=8)
            pygame.draw.rect(self.screen, (120, 180, 240) if selected else (80, 80, 100), rect, 2, border_radius=8)
            f = self.font_b.render(name, True, (255, 255, 255) if selected else (200, 200, 200))
            self.screen.blit(f, (rect.x + 30, rect.y + 10))
        # описание выбранного режима — под кнопками (не наезжает на заголовок)
        _, _, mdesc = self.mode_items[self.mode_selection]
        df = self.font.render(mdesc, True, (200, 220, 255))
        self.screen.blit(df, (WIDTH//2 - df.get_width()//2, 340 + len(self.mode_items)*80 + 6))
        hint = self.font_s.render("стрелки/W,S — выбор, Enter — начать, Esc — назад к размеру", True, (160, 160, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 40))

    def handle_event(self, e):
        if self.state == 'menu': self._handle_menu_event(e); return
        if self.state == 'slots': self._handle_slot_event(e); return
        if self.state == 'size_select': self._handle_size_event(e); return
        if self.state == 'mode_select': self._handle_mode_event(e); return
        if self.state == 'settings': self._handle_settings_event(e); return
        if self.state == 'controls': self._handle_controls_event(e); return
        if self.state == 'multiplayer': self._handle_mp_event(e); return
        if self.state == 'leaderboard': self._handle_leaderboard_event(e); return
        if self.state == 'browser': self._handle_browser_event(e); return
        if self.state == 'pause': self._handle_pause_event(e); return
        if self.chest_ui:
            if e.type == pygame.KEYDOWN and e.key == pygame.K_ESCAPE:
                # «взятый» предмет возвращается в исходный слот, потом закрытие
                if self.drag_item and self.drag_slot:
                    self._set_slot_item(*self.drag_slot, self.drag_item)
                    self.drag_item = None; self.drag_slot = None
                self.chest_ui = None; return
            if e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
                if getattr(self, '_chest_withdraw_rect', None) and self._chest_withdraw_rect.collidepoint(e.pos):
                    self._chest_withdraw_all(); return
                if getattr(self, '_chest_deposit_rect', None) and self._chest_deposit_rect.collidepoint(e.pos):
                    self._chest_deposit_all(); return
                if self._get_slot_at(e.pos): self._start_drag(e.pos)
                else: self.chest_ui = None  # клик мимо панелей — закрыть
                return
            if e.type == pygame.MOUSEBUTTONUP and e.button == 1:
                if self.drag_item: self._drop_drag(e.pos)
                return
            return
        if self.show_map:
            if e.type == pygame.KEYDOWN and (e.key == settings.key('map') or e.key == pygame.K_ESCAPE):
                self.show_map = False; return
            if e.type == pygame.MOUSEWHEEL:
                self._map_zoom_at(pygame.mouse.get_pos(), 1.25 if e.y > 0 else 0.8)
                return
            if e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
                self._map_drag = e.pos; return
            if e.type == pygame.MOUSEBUTTONUP and e.button == 1:
                self._map_drag = None; return
            if e.type == pygame.MOUSEMOTION and getattr(self, '_map_drag', None):
                self._map_pan(e.pos[0] - self._map_drag[0], e.pos[1] - self._map_drag[1])
                self._map_drag = e.pos
                return
        if e.type == pygame.KEYDOWN:
            # чат
            if self.chat_open:
                if e.key == pygame.K_ESCAPE:
                    self.chat_open = False; self.chat_input = ''
                elif e.key == pygame.K_RETURN:
                    text = self.chat_input.strip()
                    self.chat_open = False
                    self.chat_input = ''
                    if not text:
                        return
                    if text.startswith('/'):
                        self._chat_command(text)
                        return
                    line = f"{self.net.nickname}: {text}"
                    self._add_chat(line)
                    if self.net.mode and self.net.connected:
                        self.net.send({'t': 'chat', 'text': line})
                elif e.key == pygame.K_BACKSPACE:
                    self.chat_input = self.chat_input[:-1]
                else:
                    if e.unicode and len(self.chat_input) < 80 and e.unicode.isprintable():
                        self.chat_input += e.unicode
                return
            if e.key == pygame.K_t and self.net.mode:
                self.chat_open = True
                self.chat_input = ''
                return
            if e.key == pygame.K_r and self.is_client and not self.net.connected:
                set_msg("Реконнект...")
                if self.net.try_reconnect():
                    set_msg("Переподключение...")
                else:
                    set_msg(self.net.status or "Реконнект не удался")
                return
            if e.key == settings.key('pause'):
                if self.show_shop: self.show_shop = None
                elif self.show_inv: self.show_inv = False; self._trash_discard()
                elif self.show_craft: self.show_craft = False
                elif self.show_stats: self.show_stats = False
                elif self.show_map: self.show_map = False
                elif self.chest_ui: self.chest_ui = None
                else:
                    self.pause_selection = 0
                    self.state = 'pause'
            elif e.key == settings.key('inventory'):
                self.show_inv = not self.show_inv
                if self.show_inv: self.tut_inv_open = True  # туториал: инвентарь открыт
                else: self._trash_discard()  # закрыли инвентарь — мусорка очищается
                self.show_craft = False; self.show_stats = False; self.show_shop = None; self.show_map = False
                self.drag_slot = None; self.drag_item = None
            elif e.key == settings.key('craft'):
                self.show_craft = not self.show_craft
                self.show_inv = False; self._trash_discard(); self.show_stats = False; self.show_shop = None; self.show_map = False
            elif e.key == settings.key('stats'):
                self.show_stats = not self.show_stats
                self.show_inv = False; self._trash_discard(); self.show_craft = False; self.show_shop = None; self.show_map = False
            elif e.key == settings.key('map'):
                self.show_map = not self.show_map
                self.show_inv = False; self._trash_discard(); self.show_craft = False; self.show_stats = False; self.show_shop = None
            elif e.key == settings.key('save'): self.save()
            elif e.key == settings.key('load'): self.load()
            elif e.key in (settings.key('use'), pygame.K_v): self.use_selected()
            elif e.key == settings.key('drop'):
                sel = inv.get_selected()
                if sel: inv.consume_selected(); set_msg(f"Выброшено: {item_name(sel[0])}")
            elif e.key == settings.key('interact'): self.try_interact()
            elif pygame.K_1 <= e.key <= pygame.K_9: inv.selected = e.key - pygame.K_1
            elif e.key == pygame.K_0: inv.selected = 9
            if self.show_craft:
                if e.key == pygame.K_UP: self.craft_scroll = max(0, self.craft_scroll - 1)
                elif e.key == pygame.K_DOWN: self.craft_scroll = min(max(0, len(RECIPES)-12), self.craft_scroll + 1)
                elif e.key == pygame.K_RETURN:
                    for r in RECIPES:
                        if self.can_craft(r): self.do_craft(r); break
        elif e.type == pygame.MOUSEBUTTONDOWN:
            if e.button == 1:
                if self.show_stats and self.net.mode == 'host':
                    # кнопки кика в списке игроков
                    for cid, r in getattr(self, 'stats_kick_rects', []):
                        if r.collidepoint(e.pos):
                            self.net.kick(cid)
                            return
                if self.show_inv and getattr(self, 'mode', 'survival') == 'creative':
                    if self._creative_click(e.pos): return
                if self.show_inv: self._start_drag(e.pos)
                elif self.show_map: self.show_map = False
                elif not (self.show_craft or self.show_stats or self.show_shop):
                    self.mouse_held = True
                    sel = inv.get_selected()
                    if sel and ITEMS.get(sel[0],{}).get('type') in ('sword','bow','staff','book','summon','throwable','pet','consumable','bucket'):
                        self.use_selected()
                else: self._handle_menu_click(e.pos)
            elif e.button == 3:
                if not (self.show_inv or self.show_craft or self.show_stats or self.show_shop or self.show_map or self.chest_ui):
                    wx, wy = self.mouse_world; tx, ty = int(wx//TILE), int(wy//TILE)
                    if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                        b = self.world[tx][ty]
                        if b == CHEST and (tx, ty) in self.chests:
                            self.chest_ui = Chest(tx*TILE, ty*TILE, self.chests[(tx,ty)])
                            sounds.play('chest')
                            walls_map = getattr(self, 'walls', None)
                            if walls_map and 0 <= tx < WORLD_W and 0 <= ty < WORLD_H \
                                    and walls_map[tx][ty] == WALL_DUNGEON:
                                self.unlock('dungeon')
                            if (tx, ty) in getattr(self, 'structure_chests', ()):
                                self.unlock('explorer')
                            return
                        if b == DOOR:
                            self.door_open_state[(tx,ty)] = not self.door_open_state.get((tx,ty), False); return
                        if b == BED:
                            self.player.respawn_x = tx*TILE
                            self.player.respawn_y = ty*TILE - self.player.h
                            set_msg("Точка респавна установлена!"); return
                    self.rmouse_held = True
        elif e.type == pygame.MOUSEBUTTONUP:
            if e.button == 1:
                if self.show_inv and self.drag_item: self._drop_drag(e.pos)
                self.mouse_held = False
            if e.button == 3: self.rmouse_held = False
        elif e.type == pygame.MOUSEMOTION:
            if self.drag_item: self.drag_mouse = e.pos
        elif e.type == pygame.MOUSEWHEEL:
            if self.show_craft:
                max_scroll = max(0, len(RECIPES) - 12)
                self.craft_scroll = max(0, min(max_scroll, self.craft_scroll - e.y))
            elif self.show_inv and getattr(self, 'mode', 'survival') == 'creative':
                ui = getattr(self, '_creative_ui', None)
                if ui and ui[2].collidepoint(pygame.mouse.get_pos()):
                    ids = creative_items(CREATIVE_TABS[self.creative_tab][1])
                    per_row, rows = 10, 3
                    max_scroll = max(0, (len(ids) + per_row - 1) // per_row - rows)
                    self.creative_scroll = max(0, min(max_scroll, self.creative_scroll - e.y))
            elif self.show_inv or self.show_stats or self.show_shop or self.show_map: pass
            else: inv.selected = (inv.selected - e.y) % 10

    def _update_critters(self, is_night):
        """Фауна: днём птицы и бабочки, ночью светлячки. Спавнятся у игрока, уходят за экран."""
        pcx = self.player.x
        if len(self.critters) < 7 and random.random() < 0.06:
            kind = random.choice(('bird', 'butterfly')) if not is_night else 'firefly'
            for _try in range(10):
                tx = int((pcx + random.randint(-420, 420)) // TILE)
                if not (0 <= tx < WORLD_W): continue
                ty = self.sy[tx]
                if not BLOCKS[self.world[tx][ty]]['solid'] or self.world[tx][ty - 1] != AIR: continue
                if kind == 'bird':
                    c = Critter('bird', tx * TILE + 12, ty * TILE - 8); c.state = 'sit'
                elif kind == 'butterfly':
                    c = Critter('butterfly', tx * TILE + 12, ty * TILE - random.randint(20, 60))
                else:
                    c = Critter('firefly', tx * TILE + 12, ty * TILE - random.randint(30, 100))
                self.critters.append(c)
                break
        for c in self.critters[:]:
            c.update(self.world, self.player)
            if abs(c.x - pcx) > WIDTH or abs(c.y - self.player.y) > HEIGHT + 260:
                self.critters.remove(c)

    def try_interact(self):
        pcx = self.player.x + self.player.w/2; pcy = self.player.y + self.player.h/2
        for npc in self.npcs:
            if math.hypot(npc.x-pcx, npc.y-pcy) < TILE*2.5:
                if npc.kind == 'nurse':
                    self.player.hp = self.player.maxhp; set_msg("Медсестра вылечила!"); sounds.play('potion')
                elif npc.kind == 'merchant': self.show_shop = npc
                else: set_msg("Гайд: используй верстак!")
                break

    def _handle_menu_event(self, e):
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w): self.menu_selection = (self.menu_selection - 1) % len(self.menu_items)
            elif e.key in (pygame.K_DOWN, pygame.K_s): self.menu_selection = (self.menu_selection + 1) % len(self.menu_items)
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                idx = self.menu_selection
                if idx == 0: self.state = 'slots'; self.slot_selection = 0
                elif idx == 1: self.state = 'multiplayer'; self.mp_selection = 0; self.join_typing = False
                elif idx == 2: self.state = 'leaderboard'; self._load_leaderboard()
                elif idx == 3: self.state = 'browser'; self.browser_selection = 0; self._browser_start()
                elif idx == 4: self.state = 'settings'; self.settings_selection = 0; self.waiting_for_key = None
                elif idx == 5: self.state = 'controls'; self.controls_scroll = 0
                elif idx == 6: self._safe_quit()
            elif e.key == pygame.K_ESCAPE:
                self._safe_quit()
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(len(self.menu_items)):
                y = 300 + i * 65
                if pygame.Rect(WIDTH//2 - 200, y - 20, 400, 52).collidepoint(mx, my):
                    self.menu_selection = i
                    self._handle_menu_event(pygame.event.Event(pygame.KEYDOWN, key=pygame.K_RETURN))
                    break

    def _handle_mp_event(self, e):
        if self.nick_typing:
            if e.type == pygame.KEYDOWN:
                if e.key in (pygame.K_ESCAPE, pygame.K_RETURN):
                    self.nick_typing = False
                    if not self.net.nickname.strip():
                        self.net.nickname = 'Игрок'
                elif e.key == pygame.K_BACKSPACE:
                    self.net.nickname = self.net.nickname[:-1]
                elif e.unicode and e.unicode.isprintable() and len(self.net.nickname) < 16:
                    self.net.nickname += e.unicode
            return
        if self.join_typing:
            if e.type == pygame.KEYDOWN:
                if e.key == pygame.K_ESCAPE:
                    self.join_typing = False
                elif e.key == pygame.K_RETURN:
                    self.join_typing = False
                    ip = self.join_ip.strip() or '127.0.0.1'
                    set_msg(f"Подключение к {ip}...")
                    if self.net.start_client(ip):
                        self.is_client = True
                        self.state = 'play'
                        self.current_slot = None
                        self._remember_server(ip)
                    else:
                        set_msg(self.net.status or "Ошибка подключения")
                elif e.key == pygame.K_BACKSPACE:
                    self.join_ip = self.join_ip[:-1]
                else:
                    ch = e.unicode
                    if ch and (ch.isalnum() or ch in '.:-_') and len(self.join_ip) < 64:
                        self.join_ip += ch
            return
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.mp_selection = (self.mp_selection - 1) % len(self.mp_items)
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.mp_selection = (self.mp_selection + 1) % len(self.mp_items)
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                self._mp_activate(self.mp_selection)
            elif e.key == pygame.K_ESCAPE:
                self.net.stop(); self.state = 'menu'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(len(self.mp_items)):
                y = 165 + i * 52
                if pygame.Rect(WIDTH//2 - 220, y - 14, 440, 44).collidepoint(mx, my):
                    self.mp_selection = i
                    self._mp_activate(i)
                    break
            if pygame.Rect(WIDTH//2 - 220, 390, 440, 36).collidepoint(mx, my):
                self.nick_typing = True; self.join_typing = False
            if pygame.Rect(WIDTH//2 - 220, 435, 440, 36).collidepoint(mx, my):
                self.join_typing = True; self.nick_typing = False

    def _mp_activate(self, i):
        item = self.mp_items[i]
        if item == 'Назад':
            self.net.stop(); self.state = 'menu'
        elif item == 'Создать хост':
            self.reset('medium')
            self.current_slot = None
            self.is_client = False
            if self.net.start_host():
                self.state = 'play'
                self.unlock('multiplayer')
                rip = _get_radmin_ip()
                if rip:
                    set_msg(f"Radmin: друг вводит {rip}:{self.net.port}")
                else:
                    set_msg(f"Хост :{self.net.port} | Включите Radmin VPN и пересоздайте хост")
            else:
                set_msg(self.net.status or "Не удалось создать хост")
        elif item == 'Подключиться':
            self.join_typing = True
            self.nick_typing = False
        elif item == 'Реконнект':
            self.is_client = True
            if self.net.try_reconnect():
                self.state = 'play'
                set_msg("Реконнект...")
            else:
                set_msg(self.net.status or "Нет IP для реконнекта")

    def _handle_settings_event(self, e):
        if self.waiting_for_key is not None:
            if e.type == pygame.KEYDOWN:
                if e.key == pygame.K_ESCAPE: self.waiting_for_key = None; return
                settings.bind(self.waiting_for_key, e.key); self.waiting_for_key = None
            return
        if e.type == pygame.KEYDOWN:
            if e.key == pygame.K_ESCAPE:
                settings.save()
                self.state = 'pause' if getattr(self, 'settings_from_pause', False) else 'menu'
                self.settings_from_pause = False
                return
            if e.key in (pygame.K_UP, pygame.K_w): self.settings_selection = (self.settings_selection - 1) % len(self.settings_actions)
            elif e.key in (pygame.K_DOWN, pygame.K_s): self.settings_selection = (self.settings_selection + 1) % len(self.settings_actions)
            elif e.key == pygame.K_LEFT:
                action = self.settings_actions[self.settings_selection]
                if action in ('volume', 'ui_scale'): self._settings_step(action, -1)
                elif action in ('particle_quality', 'light_quality', 'render_distance'): settings.cycle_quality(action)
            elif e.key == pygame.K_RIGHT:
                action = self.settings_actions[self.settings_selection]
                if action in ('volume', 'ui_scale'): self._settings_step(action, +1)
                elif action in ('particle_quality', 'light_quality', 'render_distance'): settings.cycle_quality(action)
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                action = self.settings_actions[self.settings_selection]
                if action == 'back': settings.save(); self.state = 'pause' if getattr(self, 'settings_from_pause', False) else 'menu'; self.settings_from_pause = False
                elif action in ('volume', 'ui_scale'): self._settings_step(action, +1)
                elif action in ('particle_quality', 'light_quality', 'render_distance'):
                    settings.cycle_quality(action)
                else: self.waiting_for_key = action
            elif e.key == pygame.K_r:
                settings.bindings = dict(DEFAULT_BINDINGS); settings.save()
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos; base_y = 100
            for i, action in enumerate(self.settings_actions):
                y = base_y + i * 40
                if y > HEIGHT - 60: break
                if pygame.Rect(WIDTH//2 - 350, y - 14, 700, 34).collidepoint(mx, my):
                    self.settings_selection = i
                    if action == 'back': settings.save(); self.state = 'pause' if getattr(self, 'settings_from_pause', False) else 'menu'; self.settings_from_pause = False
                    elif action in ('volume', 'ui_scale'):
                        mb = pygame.Rect(WIDTH//2 + 350 - 186, y + 6, 24, 22)
                        pb = pygame.Rect(WIDTH//2 + 350 - 28, y + 6, 24, 22)
                        if mb.collidepoint(mx, my): self._settings_step(action, -1)
                        else: self._settings_step(action, +1)  # кнопка + или вся строка
                    elif action in ('particle_quality', 'light_quality', 'render_distance'):
                        settings.cycle_quality(action)
                    else: self.waiting_for_key = action
                    break

    def _handle_controls_event(self, e):
        if e.type == pygame.KEYDOWN:
            if e.key == pygame.K_ESCAPE: self.state = 'menu'
            elif e.key in (pygame.K_UP, pygame.K_w): self.controls_scroll = max(0, self.controls_scroll - 1)
            elif e.key in (pygame.K_DOWN, pygame.K_s): self.controls_scroll = min(len(BINDING_LABELS)-1, self.controls_scroll + 1)
        elif e.type == pygame.MOUSEWHEEL:
            self.controls_scroll = max(0, min(len(BINDING_LABELS)-1, self.controls_scroll - e.y))

    def _trash_discard(self):
        # как в террарии: при закрытии инвентаря содержимое мусорки уничтожается
        self.trash_item = None

    def _inv_origin(self):
        """Левый верхний угол сетки инвентаря (стиль Террарии: слева сверху)."""
        return (20, 132)

    def _trash_rect(self):
        """Мусорка прямо под самым нижним правым слотом инвентаря (как в Террарии)."""
        sx, sy = self._inv_origin()
        return pygame.Rect(sx + 9*(TILE+4), sy + 5*(TILE+4), TILE, TILE)

    def _get_slot_at(self, pos):
        mx, my = pos
        if self.chest_ui is not None:
            cw = 5*TILE + 4*4
            cx0 = WIDTH - cw - 40; cy0 = 120
            for r in range(3):
                for c in range(5):
                    x = cx0 + c*(TILE+4); y = cy0 + r*(TILE+4)
                    if pygame.Rect(x, y, TILE, TILE).collidepoint(mx, my): return ('chest', r*5 + c)
            sx, sy = self._inv_origin()
            for i in range(50):
                row, col = i//10, i%10
                px = sx + col*(TILE+4); py = sy + row*(TILE+4)
                if pygame.Rect(px, py, TILE, TILE).collidepoint(mx, my): return ('inv', i)
            # клик между слотами панелей — не закрывать сундук
            grid_rect = pygame.Rect(sx - 6, sy - 6, 10*(TILE+4) + 12, 5*(TILE+4) + 12)
            chest_rect = pygame.Rect(cx0 - 6, cy0 - 6, cw + 12, 3*(TILE+4) + 92)
            if grid_rect.collidepoint(mx, my) or chest_rect.collidepoint(mx, my):
                return ('panel', None)
            return None
        if self.show_inv:
            sx, sy = self._inv_origin()
            for i in range(50):
                row, col = i//10, i%10
                px = sx + col*(TILE+4); py = sy + row*(TILE+4)
                if pygame.Rect(px, py, TILE, TILE).collidepoint(mx, my): return ('inv', i)
            arm_x = WIDTH - TILE - 24; arm_y = sy  # колонки брони/аксессуаров у правого края
            for i, part in enumerate(['helm','chest','legs']):
                py = arm_y + i*(TILE+4)
                if pygame.Rect(arm_x, py, TILE, TILE).collidepoint(mx, my): return ('armor', part)
            for i in range(3):
                py = arm_y + 3*(TILE+4) + 30 + i*(TILE+4)
                if pygame.Rect(arm_x, py, TILE, TILE).collidepoint(mx, my): return ('acc', i)
            if self._trash_rect().collidepoint(mx, my): return ('trash', None)
        return None

    def _get_slot_item(self, kind, key):
        if kind == 'chest':
            ch = self.chest_ui
            if ch is None or key >= len(ch.slots): return None
            return ch.slots[key]
        if kind == 'inv': return inv.slots[key]
        if kind == 'armor':
            iid = inv.armor[key]; return (iid, 1) if iid else None
        if kind == 'acc':
            iid = inv.accessories[key]; return (iid, 1) if iid else None
        if kind == 'trash': return self.trash_item
        return None

    def _set_slot_item(self, kind, key, item):
        if kind == 'chest':
            if self.chest_ui is None: return
            ch = self.chest_ui
            if key >= len(ch.slots): return
            ch.slots[key] = item
            d = {}
            for entry in ch.slots:
                if entry and entry[0] and entry[1] and entry[1] > 0:
                    d[entry[0]] = d.get(entry[0], 0) + entry[1]
            ch.items.clear(); ch.items.update(d)  # dict остаётся живым для сейва/сети
            self._sync_chest(int(ch.x // TILE), int(ch.y // TILE))
            return
        if kind == 'inv': inv.slots[key] = item
        elif kind == 'armor': inv.armor[key] = item[0] if item else None
        elif kind == 'acc': inv.accessories[key] = item[0] if item else None
        elif kind == 'trash': self.trash_item = item

    def _chest_deposit_all(self):
        """«Сложить всё»: перенос всего инвентаря в открытый сундук со стекованием."""
        ch = self.chest_ui
        if ch is None: return
        merged = dict(ch.items)
        moved = 0
        for i in range(len(inv.slots)):
            item = inv.slots[i]
            if not item: continue
            iid, cnt = item
            if len(merged) >= 15 and iid not in merged:
                continue  # сундук полон по видам предметов
            merged[iid] = merged.get(iid, 0) + cnt
            inv.slots[i] = None
            moved += 1
        if moved:
            ch.items.clear(); ch.items.update(merged)
            ch.slots = (list(ch.items.items()) + [None] * 15)[:15]
            self._sync_chest(int(ch.x // TILE), int(ch.y // TILE))
            sounds.play('chest')
            set_msg("Инвентарь сложен в сундук")
        else:
            set_msg("Сундук полон!")

    def _chest_withdraw_all(self):
        """«Забрать всё»: перенос содержимого сундука в инвентарь со стекованием."""
        ch = self.chest_ui
        if ch is None: return
        if not any(e for e in ch.slots):
            set_msg("Сундук пуст"); return
        leftover = []
        for entry in list(ch.slots):
            if not entry or not entry[0] or entry[1] <= 0: continue
            iid, cnt = entry
            for i in range(len(inv.slots)):
                if cnt <= 0: break
                s = inv.slots[i]
                if s and s[0] == iid:
                    inv.slots[i] = (iid, s[1] + cnt); cnt = 0
            for i in range(len(inv.slots)):
                if cnt <= 0: break
                if inv.slots[i] is None:
                    inv.slots[i] = (iid, cnt); cnt = 0
            if cnt > 0: leftover.append((iid, cnt))
        ch.items.clear()
        ch.items.update(dict(leftover))
        ch.slots = (list(ch.items.items()) + [None] * 15)[:15]
        self._sync_chest(int(ch.x // TILE), int(ch.y // TILE))
        sounds.play('chest')
        if leftover:
            set_msg("Инвентарь полон — часть осталась в сундуке")
        else:
            set_msg("Сундук забран в инвентарь")

    def _can_place_in(self, kind, key, iid):
        if kind in ('inv', 'chest'): return True
        if kind == 'trash': return True
        if iid is None: return True
        info = ITEMS.get(iid, {}); t = info.get('type', '')
        if kind == 'armor': return t == f'armor_{key}'
        if kind == 'acc': return t == 'acc'
        return False

    def _start_drag(self, pos):
        slot = self._get_slot_at(pos)
        if not slot: return
        item = self._get_slot_item(*slot)
        if not item: return
        self.drag_slot = slot; self.drag_item = item
        self._set_slot_item(*slot, None)

    def _drop_drag(self, pos):
        if not self.drag_item or not self.drag_slot: return
        target = self._get_slot_at(pos)
        src_kind = self.drag_slot[0]
        csrc = src_kind == 'creative'      # источник бесконечен — возвращать нечего
        trash_src = src_kind == 'trash'    # предмет достали из мусорки
        def _restore():
            # креатив: вернуть некуда; из мусорки обратно в мусорку можно
            if not csrc or trash_src:
                self._set_slot_item(*self.drag_slot, self.drag_item)
        def _clear():
            self.drag_slot = None; self.drag_item = None
        if target is None:
            # из мусорки (как и из креатива) выброс мимо слотов уничтожает предмет
            _restore(); _clear(); return
        tk, tkey = target
        if tk == self.drag_slot[0] and tkey == self.drag_slot[1]:
            _restore(); _clear(); return
        titem = self._get_slot_item(tk, tkey)
        if tk == 'trash':
            # бросок в мусорку — «положить следующий»: прежний предмет уничтожается
            self.trash_item = self.drag_item
            _clear(); return
        if not self._can_place_in(tk, tkey, self.drag_item[0]):
            _restore(); _clear(); return
        if titem and titem[0] != self.drag_item[0] and not self._can_place_in(src_kind, None, titem[0]) and not csrc:
            _restore(); _clear(); return
        if titem and titem[0] == self.drag_item[0]:
            self._set_slot_item(tk, tkey, (titem[0], titem[1] + self.drag_item[1]))
        else:
            self._set_slot_item(tk, tkey, self.drag_item)
            if not csrc: self._set_slot_item(*self.drag_slot, titem)
            # из креатива — старое содержимое просто заменяется;
            # из мусорки старый предмет уезжает обратно в мусорку
        _clear()

    def _handle_menu_click(self, pos):
        mx, my = pos
        if self.show_shop:
            py = 120
            # (предмет, цена в меди-экв., сколько выдают за покупку)
            items = [(HEALTH_POTION,25,1),(MANA_POTION,25,1),(TORCH,8,5),
                     (ARROW,20,20),(COPPER_INGOT,20,1),(DYNAMITE,90,1),(BED,45,1)]
            if self.show_shop.kind == 'guide':
                items = [(TORCH,6,5),(PLANKS,12,10),(WOOD_PICK,30,1),(WOOD_SWORD,25,1)]
            for i, (iid, price, cnt) in enumerate(items):
                if pygame.Rect(WIDTH//2-300, py+i*50, 600, 44).collidepoint(mx, my):
                    if spend_coins(price):
                        inv.add(iid, cnt)
                        sounds.play('buy'); set_msg(f"Куплено: {item_name(iid)}")
                    else:
                        set_msg("Не хватает монет!")
                    return
            # ряд продажи: клик по слоту хотбара продаёт предмет
            sell_y = 500
            sx = WIDTH//2 - 10*TILE//2 - 50
            for i in range(10):
                px = sx + i*TILE + i*4
                if pygame.Rect(px, sell_y, TILE, TILE).collidepoint(mx, my):
                    slot = inv.slots[i]
                    if not slot:
                        set_msg("Здесь пусто"); return
                    iid, cnt = slot
                    price = value_of(iid) * cnt
                    if price <= 0:
                        set_msg("Это нельзя продать"); return
                    inv.slots[i] = None
                    add_coins(price)
                    sounds.play('buy')
                    set_msg(f"Продано: {item_name(iid)} x{cnt} за {money_str()} прибавки")
                    return
        elif self.show_craft:
            px = WIDTH//2 - 380; py = 120; visible = 12; start = self.craft_scroll
            drawn = 0
            for i, r in enumerate(RECIPES):
                if i < start: continue
                if drawn >= visible: break
                if pygame.Rect(px, py + drawn*46, 760, 42).collidepoint(mx, my):
                    if self.can_craft(r): self.do_craft(r)
                    else: set_msg("Не хватает ресурсов!")
                    return
                drawn += 1

    def draw(self):
        camx, camy = int(self.camx), int(self.camy)
        is_night = self.time > DAY_LENGTH * 0.55
        f_day = self.time / DAY_LENGTH
        nightness = _nightness(f_day)
        self.nightness = nightness
        sky, horizon = _sky_palette(f_day)
        if self.blood_moon:
            sky = (min(255, sky[0] + 90), max(0, sky[1] - 20), max(0, sky[2] - 15))
            horizon = (min(255, horizon[0] + 70), max(0, horizon[1] - 30), max(0, horizon[2] - 20))
        if self.weather == 'rain':
            sky = tuple(max(0, c-60) for c in sky); horizon = tuple(max(0, c-60) for c in horizon)
        # фон по биому: палитра гор/деревьев/облаков с плавным переходом
        try:
            bg_key = self._player_biome_key()
        except Exception:
            bg_key = 'forest'
        pal = _bg_palette(bg_key)
        if not hasattr(self, '_bg_cur') or len(self._bg_cur) != 5:
            self._bg_cur = [list(c) for c in pal]
        for _pi in range(5):
            for _pj in range(3):
                self._bg_cur[_pi][_pj] += (pal[_pi][_pj] - self._bg_cur[_pi][_pj]) * 0.07
        bg_cur = [tuple(int(max(0, min(255, round(c)))) for c in comp) for comp in self._bg_cur]
        tint = bg_cur[4]
        sky = tuple(max(0, min(255, sky[i] + tint[i])) for i in range(3))
        horizon = tuple(max(0, min(255, horizon[i] + tint[i] // 2)) for i in range(3))
        # квантование цвета → градиент пересобирается редко даже на рассвете/закате
        sky_q = tuple(c // 6 * 6 for c in sky)
        horizon_q = tuple(c // 6 * 6 for c in horizon)
        sky_key = (sky_q, horizon_q, self.blood_moon, self.weather)
        if getattr(self, '_sky_key', None) != sky_key or not hasattr(self, '_sky_surf'):
            self._sky_key = sky_key
            self._sky_surf = pygame.Surface((WIDTH, HEIGHT))
            for i in range(HEIGHT):
                tt = i / HEIGHT
                c = (int(sky_q[0]*(1-tt) + horizon_q[0]*tt), int(sky_q[1]*(1-tt) + horizon_q[1]*tt), int(sky_q[2]*(1-tt) + horizon_q[2]*tt))
                pygame.draw.line(self._sky_surf, c, (0, i), (WIDTH, i))
        self.screen.blit(self._sky_surf, (0, 0))
        # звёзды: статичное поле, плавно проявляются к ночи, мерцают
        if nightness > 0.02:
            if not hasattr(self, '_stars'):
                rng_st = random.Random(2024)
                self._stars = [(rng_st.randint(0, WIDTH - 1), rng_st.randint(0, 340),
                                rng_st.choice((1, 1, 2)), rng_st.uniform(0, 6.28))
                               for _ in range(110)]
            now_ms = pygame.time.get_ticks() * 0.003
            for sx2, sy2, sr, ph in self._stars:
                tw = 0.55 + 0.45 * math.sin(now_ms + ph)
                b = int((150 + 105 * tw) * nightness)
                if b > 6:
                    pygame.draw.circle(self.screen, (b, b, min(255, b + 40)), (sx2, sy2), sr)
                    if sr == 2 and tw > 0.8:
                        pygame.draw.line(self.screen, (b, b, min(255, b + 40)), (sx2 - 4, sy2), (sx2 + 4, sy2), 1)
                        pygame.draw.line(self.screen, (b, b, min(255, b + 40)), (sx2, sy2 - 4), (sx2, sy2 + 4), 1)
        # параллакс: силуэты по биому + ПЛАВНЫЙ кроссфейд стиля при смене биома
        pq = settings.particle_quality
        style = {'forest': 'hills', 'swamp': 'marsh', 'jungle': 'canopy', 'desert': 'dunes',
                 'snow': 'peaks', 'crimson': 'spikes', 'ocean': 'islands'}.get(bg_key, 'peaks')
        if not hasattr(self, '_bg_style_cur'):
            self._bg_style_cur = style; self._bg_style_prev = style; self._bg_style_t = 1.0
        if style != self._bg_style_cur:
            self._bg_style_prev = self._bg_style_cur; self._bg_style_cur = style
            self._bg_style_t = 0.0
        if self._bg_style_t < 1.0:
            self._bg_style_t = min(1.0, self._bg_style_t + 0.03)
        def _far_shape(style_, cf, i, gx):
            if style_ == 'dunes':
                hh = 100 + (i * 53) % 60
                pygame.draw.ellipse(self.screen, cf, (gx - 70, 500 - hh, 290, hh * 2))
            elif style_ == 'peaks':
                pk = 300 + (i * 41) % 60
                pygame.draw.polygon(self.screen, cf, [(gx, 500), (gx + 75, pk), (gx + 150, 500)])
                pygame.draw.polygon(self.screen, lighten(cf, 55), [(gx + 51, pk + 23), (gx + 75, pk), (gx + 99, pk + 23)])
            elif style_ == 'spikes':
                s1 = 360 + (i * 37) % 50; s2 = 300 + (i * 29) % 70
                pygame.draw.polygon(self.screen, cf, [(gx, 500), (gx + 34, s1), (gx + 62, 500)])
                pygame.draw.polygon(self.screen, cf, [(gx + 55, 500), (gx + 95, s2), (gx + 135, 500)])
                pygame.draw.polygon(self.screen, lighten(cf, 40), [(gx + 86, s2 + 18), (gx + 95, s2), (gx + 104, s2 + 18)])
            elif style_ == 'hills':
                hh = 110 + (i * 47) % 55
                pygame.draw.circle(self.screen, cf, (gx + 75, 500 + 55), int(hh * 1.15))
            elif style_ == 'canopy':
                pygame.draw.circle(self.screen, cf, (gx + 40, 480), 85 + (i * 31) % 50)
                pygame.draw.circle(self.screen, cf, (gx + 115, 470), 75 + (i * 17) % 45)
            elif style_ == 'islands':
                iy = 432 + (i * 43) % 18
                pygame.draw.ellipse(self.screen, cf, (gx + 10, iy, 130, 44))
                pygame.draw.polygon(self.screen, cf, [(gx + 40, iy + 6), (gx + 75, iy - 42), (gx + 110, iy + 6)])
            else:  # marsh: плоские холмы-заросли
                pygame.draw.ellipse(self.screen, cf, (gx, 462 + (i * 29) % 12, 210, 92))
        def _mid_shape(style_, cm, i, gx):
            if style_ == 'dunes':
                hh = 60 + (i * 43) % 40
                pygame.draw.ellipse(self.screen, cm, (gx - 40, 500 - hh, 210, hh * 2))
            elif style_ == 'peaks':
                pk = 390 + (i * 23) % 40
                pygame.draw.polygon(self.screen, cm, [(gx, 500), (gx + 60, pk), (gx + 120, 500)])
            elif style_ == 'spikes':
                s1 = 400 + (i * 19) % 30
                pygame.draw.polygon(self.screen, cm, [(gx + 20, 500), (gx + 55, s1), (gx + 90, 500)])
            elif style_ == 'hills':
                pygame.draw.circle(self.screen, cm, (gx + 60, 510), 95 + (i * 37) % 30)
            elif style_ == 'canopy':
                pygame.draw.circle(self.screen, cm, (gx + 30, 490), 55 + (i * 23) % 30)
                pygame.draw.circle(self.screen, cm, (gx + 88, 495), 45 + (i * 13) % 25)
            elif style_ == 'islands':
                pygame.draw.ellipse(self.screen, cm, (gx + 15, 470 + (i * 31) % 10, 90, 34))
            else:
                pygame.draw.ellipse(self.screen, cm, (gx, 478 + (i * 21) % 10, 160, 70))
        def _tree_shape(style_, ct, ct2, i, tx, th):
            if style_ == 'marsh':
                # мёртвые деревья с голыми ветвями
                pygame.draw.rect(self.screen, ct2, (tx + 20, 500 - th, 6, th))
                for ba, bl in ((-0.7, 18), (-2.5, 15), (0.6, 20)):
                    bx0 = tx + 23; by0 = 500 - th + 6
                    pygame.draw.line(self.screen, ct2, (bx0, by0),
                                     (bx0 + int(math.sin(ba) * bl), by0 - int(math.cos(ba) * bl)), 2)
            elif style_ == 'dunes':
                # кактусы: ствол + рукав
                pygame.draw.rect(self.screen, ct, (tx + 22, 500 - th, 7, th))
                pygame.draw.rect(self.screen, ct, (tx + 29, 500 - th + 8, 10, 5))
                pygame.draw.rect(self.screen, ct, (tx + 36, 500 - th - 2, 5, 15))
            elif style_ == 'peaks':
                # ели ярусами
                pygame.draw.rect(self.screen, ct2, (tx + 22, 500 - th, 5, th))
                w2 = max(10, th // 2)
                pygame.draw.polygon(self.screen, ct, [(tx + 24 - w2 // 2, 500 - th + 12), (tx + 24, 500 - th - w2 // 2), (tx + 24 + w2 // 2, 500 - th + 12)])
                pygame.draw.polygon(self.screen, ct, [(tx + 24 - w2 // 2, 500 - th // 2 + 6), (tx + 24, 500 - th), (tx + 24 + w2 // 2, 500 - th // 2 + 6)])
            elif style_ == 'canopy':
                # густая крона + свисающая лиана
                pygame.draw.rect(self.screen, ct2, (tx + 20, 500 - th, 7, th))
                pygame.draw.circle(self.screen, ct, (tx + 23, 500 - th), 27)
                pygame.draw.circle(self.screen, ct, (tx + 8, 500 - th + 6), 18)
                pygame.draw.line(self.screen, ct, (tx + 23, 500 - th + 24), (tx + 21, 500 - th + 40), 1)
            elif style_ == 'spikes':
                # кривые шипастые деревья багрянца
                pygame.draw.rect(self.screen, ct2, (tx + 21, 500 - th, 5, th))
                pygame.draw.line(self.screen, ct2, (tx + 23, 500 - th + 8), (tx + 10, 500 - th + 2), 2)
                pygame.draw.line(self.screen, ct2, (tx + 23, 500 - th + 14), (tx + 36, 500 - th + 6), 2)
                pygame.draw.circle(self.screen, darken(ct, 25), (tx + 23, 500 - th - 2), 8)
            elif style_ == 'islands':
                # пальма: наклонный ствол и листья-лучи
                txp = tx + 23
                pygame.draw.line(self.screen, ct2, (txp, 500), (txp + 8, 500 - th), 4)
                for la in (-2.6, -1.9, -1.2, -0.5):
                    pygame.draw.line(self.screen, ct, (txp + 8, 500 - th),
                                     (txp + 8 + int(math.cos(la) * 18), 500 - th + int(math.sin(la) * 9)), 2)
            else:
                pygame.draw.rect(self.screen, ct2, (tx+20, 500-th, 6, th))
                pygame.draw.circle(self.screen, ct, (tx+23, 500-th), 25)
        if pq >= 1:
            cloud_off = int(camx * 0.1) % 400
            step = 2 if pq == 1 else 1
            c_cloud = _mix(bg_cur[3], tuple(int(c * 0.3) for c in bg_cur[3]), nightness)
            c_cloud_hi = lighten(c_cloud, 30) if nightness < 0.5 else c_cloud
            for i in range(-1, WIDTH//200 + 2, step):
                cx2 = i*200 - cloud_off; cy2 = 80 + (i * 37) % 60
                pygame.draw.circle(self.screen, c_cloud, (cx2+20, cy2), 28)
                pygame.draw.circle(self.screen, c_cloud, (cx2+50, cy2+2), 22)
                pygame.draw.circle(self.screen, c_cloud, (cx2+36, cy2-15), 19)
                if i % 3 == 0:
                    pygame.draw.circle(self.screen, c_cloud, (cx2+74, cy2+5), 15)
                    pygame.draw.circle(self.screen, c_cloud_hi, (cx2+40, cy2-22), 9)
            if pq == 2:
                # второй ряд: мелкие облака ниже, ближе к игроку
                cloud2 = int(camx * 0.16) % 300
                c2 = _mix(bg_cur[3], tuple(int(c * 0.25) for c in bg_cur[3]), min(1.0, nightness + 0.15))
                for i in range(-1, WIDTH//150 + 2):
                    cx2 = i*150 - cloud2; cy2 = 200 + (i * 29) % 45
                    pygame.draw.circle(self.screen, c2, (cx2, cy2), 13)
                    pygame.draw.circle(self.screen, c2, (cx2+17, cy2+3), 9)
        # 1-2 прохода: уходящий стиль растворяется в цвете неба, новый проявляется
        _passes = []
        if self._bg_style_t < 1.0 and self._bg_style_prev != self._bg_style_cur:
            _passes.append((self._bg_style_prev, 1.0 - self._bg_style_t))
        _passes.append((self._bg_style_cur, self._bg_style_t))
        for _st, _fade in _passes:
            col_far = _mix(horizon_q, _mix(bg_cur[0], tuple(int(c * 0.45) for c in bg_cur[0]), nightness), _fade)
            col_mid = _mix(horizon_q, _mix(bg_cur[1], tuple(int(c * 0.45) for c in bg_cur[1]), nightness), _fade)
            col_tree = _mix(horizon_q, _mix(bg_cur[2], tuple(int(c * 0.45) for c in bg_cur[2]), nightness), _fade)
            col_tree2 = _mix(horizon_q, _mix(tuple(int(c * 0.6) for c in bg_cur[2]), tuple(int(c * 0.3) for c in bg_cur[2]), nightness), _fade)
            far_off = int(camx * 0.2) % 300
            for i in range(-1, WIDTH//150 + 2):
                _far_shape(_st, col_far, i, i*150 - far_off)
            if pq >= 1:
                mid_off = int(camx * 0.35) % 250
                for i in range(-1, WIDTH//120 + 2):
                    _mid_shape(_st, col_mid, i, i*120 - mid_off)
            if pq >= 2:
                tree_off = int(camx * 0.5) % 100
                for i in range(-1, WIDTH//50 + 2):
                    tx = i*50 - tree_off; th = 60 + (i * 13) % 40
                    _tree_shape(_st, col_tree, col_tree2, i, tx, th)
            if _st == 'islands':
                # блики волн у горизонта
                wv = lighten(col_mid, 30)
                for k in range(WIDTH // 46 + 1):
                    wx = (k * 46 - int(camx * 0.25)) % (WIDTH + 46) - 23
                    wy = 452 + (k % 3) * 15
                    pygame.draw.line(self.screen, wv, (wx, wy), (wx + 24, wy), 2)
        # солнце и луна движутся по дуге над горизонтом
        if f_day < 0.58 or f_day >= 0.94:
            p_sun = ((f_day - 0.94) % 1.0) / 0.64
            sx3 = int(-40 + (WIDTH + 80) * p_sun)
            sy3 = int(470 - math.sin(math.pi * p_sun) * 370)
            pygame.draw.circle(self.screen, (255, 200, 60), (sx3, sy3), 38)
            pygame.draw.circle(self.screen, (255, 240, 120), (sx3, sy3), 28)
            pygame.draw.circle(self.screen, (255, 255, 210), (sx3, sy3), 17)
            # вращающиеся лучи
            for ra in range(8):
                aa = ra * math.pi / 4 + pygame.time.get_ticks() * 0.0006
                pygame.draw.line(self.screen, (255, 215, 90),
                                 (sx3 + int(math.cos(aa) * 46), sy3 + int(math.sin(aa) * 46)),
                                 (sx3 + int(math.cos(aa) * 62), sy3 + int(math.sin(aa) * 62)), 2)
        if 0.58 <= f_day < 0.94:
            p_m = (f_day - 0.58) / 0.36
            mx2 = int(-30 + (WIDTH + 60) * p_m)
            my2 = int(450 - math.sin(math.pi * p_m) * 350)
            if self.blood_moon:
                pygame.draw.circle(self.screen, (255, 70, 45), (mx2, my2), 40)
                pygame.draw.circle(self.screen, (215, 35, 30), (mx2, my2), 32)
                pygame.draw.circle(self.screen, (255, 100, 80), (mx2 - 9, my2 - 9), 13)
            else:
                pygame.draw.circle(self.screen, (170, 180, 205), (mx2, my2), 34)
                pygame.draw.circle(self.screen, (205, 210, 228), (mx2, my2), 27)
                # «фаза»: тёмный кружок цветом неба в этой точке
                try:
                    skyc = self._sky_surf.get_at((min(WIDTH - 1, max(0, mx2)), min(HEIGHT - 1, max(0, my2))))[:3]
                except Exception:
                    skyc = (12, 16, 44)
                pygame.draw.circle(self.screen, skyc, (mx2 + 12, my2 - 10), 21)
        # дальность прорисовки: 0=минимум, 1=норма, 2=дальше
        rd_margins = (0, 1, 3)
        rd = rd_margins[max(0, min(2, settings.render_distance))]
        t0x = max(0, int(camx // TILE) - rd); t1x = min(WORLD_W, int((camx + WIDTH) // TILE) + rd + 1)
        t0y = max(0, int(camy // TILE) - rd); t1y = min(WORLD_H, int((camy + HEIGHT) // TILE) + rd + 1)
        # ЗАДНИЙ ФОН: стены (рисуются за блоками, где блок не непрозрачный)
        walls_map = getattr(self, 'walls', None)
        if walls_map and len(walls_map) == WORLD_W:
            wc_get = WALL_COLORS.get
            screen_fill = self.screen.fill
            for tx in range(t0x, t1x):
                wcol = walls_map[tx]
                bcol = self.world[tx]
                for ty in range(t0y, t1y):
                    wv = wcol[ty]
                    if wv == WALL_NONE: continue
                    b = bcol[ty]
                    if b != AIR and b < _OPQ_N and _OPAQUE_LUT[b]: continue
                    bx = tx * TILE - camx; by = ty * TILE - camy
                    if (tx + ty) % 2:
                        c = wc_get(wv)
                        c2 = (max(0, c[0] - 9), max(0, c[1] - 9), max(0, c[2] - 9)) if c else None
                    else:
                        c2 = wc_get(wv)
                    if c2:
                        screen_fill(c2, (bx, by, TILE, TILE))
        water_list = []; lava_list = []
        rd0 = settings.render_distance == 0
        world_ref = self.world
        for tx in range(t0x, t1x):
            col_c = world_ref[tx]
            col_l = world_ref[tx - 1] if tx > 0 else None
            col_r = world_ref[tx + 1] if tx < WORLD_W - 1 else None
            for ty in range(t0y, t1y):
                b = col_c[ty]
                if b == AIR: continue
                bx = tx * TILE - camx; by = ty * TILE - camy
                if b == WATER: water_list.append((bx, by, tx, ty)); continue
                if b == LAVA: lava_list.append((bx, by, tx, ty)); continue
                color = BLOCKS[b]['color']
                if not color: continue
                if rd0:
                    nb = (True, True, True, True)
                else:
                    nb = (col_l is not None and col_l[ty] == b,
                          col_r is not None and col_r[ty] == b,
                          ty > 0 and col_c[ty - 1] == b,
                          ty < WORLD_H - 1 and col_c[ty + 1] == b)
                self.screen.blit(get_block_surface(b, color, nb, (tx * 7 + ty * 13) & 3), (bx, by))
                # Визуал добычи — трещины
                key = (tx, ty)
                if key in self.break_progress:
                    hard = BLOCKS[b]['hard']
                    need = max(1, hard * 20)
                    prog = self.break_progress[key] / need
                    if prog > 0.05:
                        crack_col = (20, 15, 10)
                        # несколько линий трещин в зависимости от прогресса
                        if prog > 0.15:
                            pygame.draw.line(self.screen, crack_col, (bx+4, by+6), (bx+12, by+18), 1)
                            pygame.draw.line(self.screen, crack_col, (bx+12, by+18), (bx+20, by+10), 1)
                        if prog > 0.35:
                            pygame.draw.line(self.screen, crack_col, (bx+18, by+4), (bx+10, by+16), 1)
                            pygame.draw.line(self.screen, crack_col, (bx+10, by+16), (bx+22, by+26), 1)
                        if prog > 0.55:
                            pygame.draw.line(self.screen, crack_col, (bx+6, by+22), (bx+16, by+8), 1)
                            pygame.draw.line(self.screen, crack_col, (bx+2, by+14), (bx+14, by+28), 1)
                        if prog > 0.75:
                            pygame.draw.line(self.screen, crack_col, (bx+24, by+12), (bx+8, by+24), 1)
                            pygame.draw.line(self.screen, crack_col, (bx+14, by+2), (bx+26, by+20), 1)
                        if prog > 0.9:
                            pygame.draw.line(self.screen, (40, 30, 20), (bx+3, by+3), (bx+28, by+28), 1)
                            pygame.draw.line(self.screen, (40, 30, 20), (bx+28, by+5), (bx+5, by+27), 1)
        if water_list:
            if not hasattr(self, '_wsurf') or self._wsurf.get_size() != (WIDTH, HEIGHT):
                self._wsurf = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
            wsurf = self._wsurf
            wsurf.fill((0, 0, 0, 0))
            now = pygame.time.get_ticks()
            for bx, by, tx, ty in water_list:
                lvl = self.water_level[tx][ty]
                if lvl <= 0: continue
                fill = max(2, int(TILE * lvl / 8))
                top = by + (TILE - fill)
                alpha = 200 if lvl >= 8 else (150 + lvl * 7); alpha = min(220, alpha)
                r = 40 + (8 - lvl) * 6; g = 90 + (8 - lvl) * 8; b = min(255, 200 + (8 - lvl) * 4)
                surf_above = ty == 0 or self.world[tx][ty-1] != WATER
                if surf_above:
                    wave = int(2 * math.sin((tx + now*0.005)))
                    pygame.draw.rect(wsurf, (r, g, b, alpha), (bx, top + wave, TILE, fill - wave))
                else: pygame.draw.rect(wsurf, (r, g, b, alpha), (bx, by, TILE, TILE))
            self.screen.blit(wsurf, (0, 0))
        if lava_list:
            if not hasattr(self, '_lsurf') or self._lsurf.get_size() != (WIDTH, HEIGHT):
                self._lsurf = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
            lsurf = self._lsurf
            lsurf.fill((0, 0, 0, 0))
            now = pygame.time.get_ticks()
            for bx, by, tx, ty in lava_list:
                lvl = self.lava_level[tx][ty]
                if lvl <= 0: continue
                fill = max(2, int(TILE * lvl / 8))
                top = by + (TILE - fill)
                alpha = 230 if lvl >= 8 else (180 + lvl * 6); alpha = min(240, alpha)
                r = 255; g = 80 + (8 - lvl) * 8; b = 20 + (8 - lvl) * 3
                surf_above = ty == 0 or self.world[tx][ty-1] != LAVA
                if surf_above:
                    wave = int(2 * math.sin((tx + now*0.003)))
                    pygame.draw.rect(lsurf, (r, g, b, alpha), (bx, top + wave, TILE, fill - wave))
                    pygame.draw.rect(lsurf, (255, 200, 100, alpha), (bx, top + wave, TILE, 2))
                else: pygame.draw.rect(lsurf, (r, g, b, alpha), (bx, by, TILE, TILE))
            self.screen.blit(lsurf, (0, 0))
        # свет: днём при низком качестве пропускаем (большой прирост FPS)
        do_light = is_night or settings.light_quality >= 1 or self.player.y > (self.sy[min(WORLD_W-1, max(0, int(self.player.x//TILE)))] if self.sy else 0) * TILE + 8 * TILE
        if do_light:
            light_surf = getattr(self, '_light_overlay', None)
            if light_surf is None or light_surf.get_size() != (WIDTH, HEIGHT):
                light_surf = self._light_overlay = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
            dark_a = int(160 + 75 * getattr(self, 'nightness', 0.0))  # плавная ночь
            light_surf.fill((0, 0, 20, dark_a))
            # карта света в разрешении тайлов → smoothscale → мягкие градиенты без пикселей.
            # Пересчёт только при смене тайлового окна / переизлучении света.
            # окно света режем по границам мира: под миром (бездна) тайлов нет,
            # иначе Surface нулевого/отрицательного размера падал при падении в бездну
            tx0c = max(0, t0x); ty0c = max(0, t0y)
            tx1c = min(t1x, WORLD_W - 1); ty1c = min(t1y, WORLD_H - 1)
            cols = tx1c - tx0c + 1; rows = ty1c - ty0c + 1
            ckey = (tx0c, ty0c, cols, rows, is_night, getattr(self, '_light_version', 0))
            sm = self._sm_surf if getattr(self, '_sm_key', None) == ckey else None
            if sm is None and cols > 0 and rows > 0:
                small = pygame.Surface((cols, rows), pygame.SRCALPHA)
                for tx in range(tx0c, tx1c + 1):
                    lcol = self.light[tx]; ccol = self.light_col[tx]
                    for ty in range(ty0c, ty1c + 1):
                        l = lcol[ty]
                        if l <= 0.08: continue
                        a = int(min(225, l * 225))
                        if a < 8: continue
                        # тёплый свет факелов/лавы против холодного небесного
                        if ccol[ty][0] > 200:
                            small.set_at((tx - t0x, ty - t0y), (255, 170, 70, a))
                        else:
                            small.set_at((tx - t0x, ty - t0y), (120, 160, 255, a))
                try:
                    sm = pygame.transform.smoothscale(small, (cols * TILE, rows * TILE))
                except Exception:
                    sm = pygame.transform.scale(small, (cols * TILE, rows * TILE))
                self._sm_key = ckey
                self._sm_surf = sm
            if sm is not None:
                light_surf.blit(sm, (tx0c * TILE - camx, ty0c * TILE - camy),
                                special_flags=pygame.BLEND_RGBA_SUB)
            self.screen.blit(light_surf, (0, 0))
        margin = 64
        for p in self.particles:
            if -margin < p.x - camx < WIDTH + margin and -margin < p.y - camy < HEIGHT + margin:
                p.draw(self.screen, camx, camy)
        for c in self.critters:
            if -40 < c.x - camx < WIDTH + 40 and -40 < c.y - camy < HEIGHT + 40:
                c.draw(self.screen, camx, camy)
        for npc in self.npcs:
            if -margin < npc.x - camx < WIDTH + margin:
                npc.draw(self.screen, camx, camy)
        for e in self.enemies:
            if -80 < e.x - camx < WIDTH + 80 and -80 < e.y - camy < HEIGHT + 80:
                e.draw(self.screen, camx, camy)
        if self.boss: self.boss.draw(self.screen, camx, camy)
        for m in getattr(self, 'meteors', []):
            m.draw(self.screen, camx, camy)
        for st in getattr(self, 'stars', []):
            st.draw(self.screen, camx, camy)
        if self.pet: self.pet.draw(self.screen, camx, camy)
        # дропы
        for d in self.world_drops:
            d.draw(self.screen, camx, camy)
        # удалённые игроки
        for rp in self._net_player_list():
            rx = int(rp.get('x', 0) - camx)
            ry = int(rp.get('y', 0) - camy)
            if rx < -60 or rx > WIDTH + 60 or ry < -60 or ry > HEIGHT + 60:
                continue
            col = (255, 120, 120) if rp.get('pvp') else (80, 180, 255)
            pygame.draw.rect(self.screen, col, (rx + 2, ry + 14, 16, 28))
            pygame.draw.circle(self.screen, (255, 220, 180), (rx + 10, ry + 10), 8)
            tag = ' [хост]' if p.get('host') else ''
            pvp_mark = ' [PvP]' if rp.get('pvp') else ''
            name = self.font_s.render((rp.get('nick') or 'Игрок') + tag + pvp_mark, True, (180, 220, 255))
            self.screen.blit(name, (rx + 10 - name.get_width()//2, ry - 30))
            rhp = max(0, min(1, rp.get('hp', 100) / 100))
            pygame.draw.rect(self.screen, (40, 0, 0), (rx, ry - 6, 20, 3))
            pygame.draw.rect(self.screen, (80, 200, 80), (rx, ry - 6, int(20 * rhp), 3))
        self.player.draw(self.screen, camx, camy)
        for p in self.projectiles: p.draw(self.screen, camx, camy)
        for ft in self.floats: ft.draw(self.screen, camx, camy, self.font_s)
        if not (self.show_inv or self.show_craft or self.show_stats or self.show_shop or self.show_map or self.chest_ui):
            wx, wy = self.mouse_world; tx, ty = int(wx//TILE), int(wy//TILE)
            if 0 <= tx < WORLD_W and 0 <= ty < WORLD_H:
                pygame.draw.rect(self.screen, (255, 255, 255), (tx*TILE-camx, ty*TILE-camy, TILE, TILE), 1)
        self.draw_ui()
        if self.boss: self.draw_boss_bar()  # бар висит весь бой, а не только интро
        if self.show_inv: self.draw_inventory()
        if self.show_craft: self.draw_craft()
        if self.show_stats: self.draw_stats()
        if self.show_shop: self.draw_shop()
        if self.show_map: self.draw_map()
        if self.chest_ui: self.draw_chest()
        if not (self.show_inv or self.show_craft or self.show_map or self.chest_ui):
            self._update_tutorial_draw()  # плашка подсказки новичку
        if self.ach_popup:
            s = pygame.Surface((400, 70), pygame.SRCALPHA); s.fill((30,30,60,220))
            f1 = self.font.render("Достижение!", True, YELLOW)
            f2 = self.font.render(f"{self.ach_popup[0]} — {self.ach_popup[1]}", True, WHITE)
            s.blit(f1, (10, 8)); s.blit(f2, (10, 38))
            self.screen.blit(s, (WIDTH//2-200, 30))
        if self.msg_timer > 0:
            f = self.font.render(self.msg, True, WHITE)
            bg = pygame.Surface((f.get_width()+20, 30), pygame.SRCALPHA); bg.fill((0,0,0,180))
            self.screen.blit(bg, (WIDTH//2 - f.get_width()//2 - 10, HEIGHT-180))
            self.screen.blit(f, (WIDTH//2 - f.get_width()//2, HEIGHT-175))
        fps_val = int(self.clock.get_fps())
        if fps_val >= 50: fps_col = (100, 255, 100)
        elif fps_val >= 30: fps_col = (255, 220, 60)
        else: fps_col = (255, 80, 80)
        fps_text = self.font_s.render(f"FPS: {fps_val}", True, fps_col)
        bg_fps = pygame.Surface((fps_text.get_width() + 14, fps_text.get_height() + 6), pygame.SRCALPHA)
        bg_fps.fill((0, 0, 0, 160))
        fps_x = WIDTH - fps_text.get_width() - 20
        fps_y = HEIGHT - fps_text.get_height() - 10
        self.screen.blit(bg_fps, (fps_x - 7, fps_y - 3))
        self.screen.blit(fps_text, (fps_x, fps_y))

    def draw_boss_bar(self):
        if not self.boss: return
        barw = 440; barh = 24; bx = WIDTH - barw - 20; by = 30
        pygame.draw.rect(self.screen, (20, 0, 0), (bx, by, barw, barh))
        hp_frac = max(0, self.boss.hp / self.boss.maxhp)
        pygame.draw.rect(self.screen, (220, 50, 50), (bx, by, int(barw*hp_frac), barh))
        pygame.draw.rect(self.screen, WHITE, (bx, by, barw, barh), 2)
        name = self.font.render(self.boss.name, True, WHITE)
        self.screen.blit(name, (bx + barw//2 - name.get_width()//2, by + 3))

    def draw_ui(self):
        bx, by = 20, 20; barw, barh = 220, 18
        set_id, set_bonus = inv.get_set_bonus()
        if set_bonus:
            bf = self.font_s.render(f"Сет: {set_bonus['name']}", True, YELLOW)
            self.screen.blit(bf, (bx, by - 20))
        pygame.draw.rect(self.screen, (60,0,0), (bx, by, barw, barh), border_radius=3)
        hpf = self.player.hp / self.player.maxhp
        pygame.draw.rect(self.screen, (220,50,50), (bx, by, int(barw*hpf), barh), border_radius=3)
        pygame.draw.rect(self.screen, WHITE, (bx, by, barw, barh), 2, border_radius=3)
        f = self.font_s.render(f"HP {int(self.player.hp)}/{self.player.maxhp}", True, WHITE)
        self.screen.blit(f, (bx+5, by+1))
        pygame.draw.rect(self.screen, (0,0,60), (bx, by+22, barw, barh), border_radius=3)
        mf = self.player.mana / self.player.max_mana
        pygame.draw.rect(self.screen, (50,100,255), (bx, by+22, int(barw*mf), barh), border_radius=3)
        pygame.draw.rect(self.screen, WHITE, (bx, by+22, barw, barh), 2, border_radius=3)
        f = self.font_s.render(f"MP {int(self.player.mana)}/{self.player.max_mana}", True, WHITE)
        self.screen.blit(f, (bx+5, by+23))
        pygame.draw.rect(self.screen, (30,30,30), (bx, by+44, barw, 8))
        xf = self.player.xp / self.player.xp_to_next
        pygame.draw.rect(self.screen, YELLOW, (bx, by+44, int(barw*xf), 8))
        f = self.font_s.render(f"LVL {self.player.level}", True, YELLOW)
        self.screen.blit(f, (bx+barw+10, by+40))
        f = self.font_s.render(f"Монеты: {money_str()}", True, (255, 215, 0))
        self.screen.blit(f, (bx, by + 56))
        if self.pvp:
            f = self.font_s.render(f"PvP ВКЛ ({self.pvp_kills})", True, (255, 120, 120))
            self.screen.blit(f, (bx + barw + 10, by + 56))
        t = self.time / DAY_LENGTH
        clock_str = "День" if 0.25 < t < 0.6 else ("Ночь" if t > 0.6 else "Рассвет")
        f = self.font_s.render(clock_str, True, WHITE)
        self.screen.blit(f, (WIDTH-100, 20))
        y_off = 40
        if self.hardmode:
            f = self.font_s.render("ХАРДМОД", True, RED)
            self.screen.blit(f, (WIDTH-100, y_off)); y_off += 18
        if self.blood_moon:
            f = self.font_s.render("КРОВАВАЯ ЛУНА", True, (255, 60, 60))
            self.screen.blit(f, (WIDTH-130, y_off)); y_off += 18
        if self.net.mode:
            net_col = (100, 255, 120) if self.net.connected else (255, 180, 60)
            label = "HOST" if self.net.mode == 'host' else "CLIENT"
            n_players = (1 + len(self.net.clients)) if self.net.mode == 'host' else (1 + len(self.net.players))
            count_str = f" {n_players}/{MAX_PLAYERS}" if self.net.connected else ""
            ping = f" {self.net.ping_ms}ms" if self.net.connected and self.net.ping_ms else ""
            if self.net.connected:
                f = self.font_s.render(f"NET {label} ●{count_str}{ping}", True, net_col)
            else:
                f = self.font_s.render(f"NET {label} ○  R=reconnect", True, net_col)
            self.screen.blit(f, (WIDTH - f.get_width() - 12, y_off))
            y_off += 18
        # чат
        chat_y = HEIGHT - 160
        for text, life in self.chat_log:
            a = min(255, life * 3)
            s = self.font_s.render(text, True, (220, 230, 255))
            bg = pygame.Surface((s.get_width() + 10, s.get_height() + 4), pygame.SRCALPHA)
            bg.fill((0, 0, 0, min(160, a)))
            self.screen.blit(bg, (16, chat_y))
            self.screen.blit(s, (21, chat_y + 2))
            chat_y -= 20
        if self.chat_open:
            box = pygame.Rect(16, HEIGHT - 130, 500, 28)
            pygame.draw.rect(self.screen, (20, 25, 40), box, border_radius=4)
            pygame.draw.rect(self.screen, (100, 180, 255), box, 1, border_radius=4)
            ct = self.font.render(f"> {self.chat_input}_", True, WHITE)
            self.screen.blit(ct, (22, HEIGHT - 126))
        hotbar_y = HEIGHT - 70
        for i in range(10):
            slot_x = WIDTH//2 - 10*TILE//2 - 50 + i*TILE + i*4
            sel = (i == inv.selected)
            offset = -4 if sel else 0
            pygame.draw.rect(self.screen, (30,30,30), (slot_x, hotbar_y + offset, TILE, TILE))
            col = (255,255,0) if sel else (80,80,80)
            pygame.draw.rect(self.screen, col, (slot_x, hotbar_y + offset, TILE, TILE), 2)
            if inv.slots[i]:
                iid, cnt = inv.slots[i]
                draw_item_icon(self.screen, iid, slot_x+2, hotbar_y+offset+2, TILE-4)
                if cnt > 1:
                    f = self.font_s.render(str(cnt), True, WHITE)
                    self.screen.blit(f, (slot_x+TILE-16, hotbar_y+offset+TILE-16))
            f = self.font_s.render(str((i+1)%10), True, WHITE)
            self.screen.blit(f, (slot_x+2, hotbar_y+offset+2))
        sel = inv.get_selected()
        if sel:
            name = item_name(sel[0])
            f = self.font.render(name, True, YELLOW)
            bg = pygame.Surface((f.get_width()+20, f.get_height()+6), pygame.SRCALPHA)
            bg.fill((0,0,0,180))
            self.screen.blit(bg, (WIDTH//2 - f.get_width()//2 - 10, HEIGHT-105))
            self.screen.blit(f, (WIDTH//2 - f.get_width()//2, HEIGHT-102))
        # постоянная миникарта
        if not (self.show_inv or self.show_craft or self.show_stats or self.show_shop or self.show_map or self.chest_ui):
            self.draw_minimap()

    def draw_creative_panel(self):
        """Вкладки + сетка предметов креатива (как в майнкрафте).
        Сохраняет прямоугольники в self._creative_ui для обработки кликов."""
        tab_rects = []
        x0, gy = self._inv_origin()
        x0 += 10*(TILE+4) + 100   # правее колонки брони/аксессуаров и подписи «Мусорка»
        tabs_y = gy + 5*(TILE+4) + 8   # под сеткой инвентаря
        x = x0
        for i, (name, cat, col) in enumerate(CREATIVE_TABS):
            f = self.font.render(name, True, WHITE)
            w = f.get_width() + 22
            r = pygame.Rect(x, tabs_y, w, 28)
            active = (i == self.creative_tab)
            pygame.draw.rect(self.screen, col if active else (45, 45, 60), r, border_radius=6)
            pygame.draw.rect(self.screen, (220, 220, 230) if active else (90, 90, 110), r, 1, border_radius=6)
            self.screen.blit(f, (r.x + 11, r.y + 6))
            tab_rects.append(r)
            x += w + 6
        ids = creative_items(CREATIVE_TABS[self.creative_tab][1])
        per_row, rows = 10, 3
        max_scroll = max(0, (len(ids) + per_row - 1) // per_row - rows)
        self.creative_scroll = max(0, min(max_scroll, self.creative_scroll))
        grid_w = per_row * (TILE+4) - 4; grid_h = rows * (TILE+4) - 4
        area = pygame.Rect(x0, tabs_y + 34, grid_w, grid_h)
        pygame.draw.rect(self.screen, (25, 25, 35), area, border_radius=6)
        pygame.draw.rect(self.screen, (80, 80, 100), area, 1, border_radius=6)
        cell_rects = []
        start = self.creative_scroll * per_row
        for k, iid in enumerate(ids[start:start + per_row*rows]):
            row, col = k // per_row, k % per_row
            px = x0 + col*(TILE+4); py = tabs_y + 34 + row*(TILE+4)
            pygame.draw.rect(self.screen, (45, 45, 55), (px, py, TILE, TILE), border_radius=4)
            pygame.draw.rect(self.screen, (95, 95, 115), (px, py, TILE, TILE), 1, border_radius=4)
            draw_item_icon(self.screen, iid, px+2, py+2, TILE-4)
            cell_rects.append((iid, pygame.Rect(px, py, TILE, TILE)))
        nname = CREATIVE_TABS[self.creative_tab][0]
        hint = self.font_s.render(
            f"{nname}: {len(ids)} предм.  ·  ЛКМ — взять стак {CREATIVE_STACK}, Shift+ЛКМ — сразу в инвентарь"
            + ("  ·  колесо — листать" if max_scroll > 0 else ""),
            True, (170, 180, 200))
        self.screen.blit(hint, (x0, area.bottom + 4))
        self._creative_ui = (tab_rects, cell_rects, area)
        return self._creative_ui

    def _creative_click(self, pos):
        """Клик по вкладке/предмету креатива. True — клик поглощён."""
        ui = getattr(self, '_creative_ui', None)
        if not ui: return False
        tab_rects, cell_rects, area = ui
        for i, r in enumerate(tab_rects):
            if r.collidepoint(pos):
                if self.creative_tab != i:
                    self.creative_tab = i; self.creative_scroll = 0
                return True
        for iid, r in cell_rects:
            if r.collidepoint(pos):
                mods = pygame.key.get_mods()
                if mods & (pygame.KMOD_SHIFT | pygame.KMOD_CTRL):
                    inv.add(iid, CREATIVE_STACK)
                else:
                    # бесконечный источник: предмет «берётся» мышью, источник не пустеет
                    self.drag_slot = ('creative', None)
                    self.drag_item = (iid, CREATIVE_STACK)
                sounds.play('craft')
                return True
        return False

    def _draw_tooltip(self, mx, my, iid):
        """Плашка у курсора: название + описание (что даёт предмет)."""
        title, lines, col = item_tooltip(iid)
        if not lines: return
        pad = 8; lh = 18
        tw = max([self.font.size(title)[0]] + [self.font.size(l)[0] for l in lines]) + pad * 2
        th = (len(lines) + 1) * lh + pad * 2 - 4
        tx = min(mx + 14, WIDTH - tw - 6); ty = min(my + 16, HEIGHT - th - 6)
        tx = max(6, tx); ty = max(6, ty)
        s = pygame.Surface((tw, th), pygame.SRCALPHA)
        s.fill((15, 15, 25, 235))
        pygame.draw.rect(s, col, (0, 0, tw, th), 2, border_radius=6)
        self.screen.blit(s, (tx, ty))
        self.screen.blit(self.font.render(title, True, col), (tx + pad, ty + pad - 3))
        for i, l in enumerate(lines):
            self.screen.blit(self.font.render(l, True, (228, 228, 235)), (tx + pad, ty + pad + lh * (i + 1) - 3))

    def _draw_inv_grid(self, sx, sy):
        """Сетка 50 слотов инвентаря (общая для экрана инвентаря и сундука)."""
        for i in range(50):
            row, col = i//10, i%10
            px = sx + col*(TILE+4); py = sy + row*(TILE+4)
            pygame.draw.rect(self.screen, (40,40,40), (px, py, TILE, TILE))
            pygame.draw.rect(self.screen, (100,100,100), (px, py, TILE, TILE), 1)
            if inv.slots[i]:
                iid, cnt = inv.slots[i]
                draw_item_icon(self.screen, iid, px+2, py+2, TILE-4)
                if cnt > 1:
                    f = self.font_s.render(str(cnt), True, WHITE)
                    self.screen.blit(f, (px+TILE-16, py+TILE-16))

    def draw_inventory(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,180))
        self.screen.blit(s, (0,0))
        creative = getattr(self, 'mode', 'survival') == 'creative'
        if creative:
            title = self.font_b.render("КРЕАТИВ", True, (150, 220, 255))
        else:
            title = self.font_b.render("Инвентарь", True, WHITE)
        sx, sy = self._inv_origin()
        self.screen.blit(title, (sx, sy - 36))
        if creative: self.draw_creative_panel()
        self._draw_inv_grid(sx, sy)
        arm_x = WIDTH - TILE - 24; arm_y = sy  # броня и аксессуары — у правого края (как в Террарии)
        f = self.font.render("Броня", True, WHITE)
        self.screen.blit(f, (arm_x + TILE - f.get_width(), arm_y - 25))
        for i, part in enumerate(['helm','chest','legs']):
            py = arm_y + i*(TILE+4)
            pygame.draw.rect(self.screen, (40,40,40), (arm_x, py, TILE, TILE))
            pygame.draw.rect(self.screen, (150,150,0), (arm_x, py, TILE, TILE), 2)
            if inv.armor[part]: draw_item_icon(self.screen, inv.armor[part], arm_x+2, py+2, TILE-4)
        f = self.font.render("Аксессуары", True, WHITE)
        self.screen.blit(f, (arm_x + TILE - f.get_width(), arm_y + 3*(TILE+4) + 10))
        for i in range(3):
            py = arm_y + 3*(TILE+4) + 30 + i*(TILE+4)
            pygame.draw.rect(self.screen, (40,40,40), (arm_x, py, TILE, TILE))
            pygame.draw.rect(self.screen, (150,0,150), (arm_x, py, TILE, TILE), 2)
            if inv.accessories[i]: draw_item_icon(self.screen, inv.accessories[i], arm_x+2, py+2, TILE-4)
        # мусорка (как в террарии): предмет лежит до следующего или до закрытия
        tr = self._trash_rect()
        f = self.font.render("Мусорка", True, (180, 120, 120))
        self.screen.blit(f, (tr.x + TILE // 2 - f.get_width() // 2, tr.y + TILE + 3))
        pygame.draw.rect(self.screen, (45, 30, 30), tr, border_radius=4)
        pygame.draw.rect(self.screen, (190, 90, 90) if self.trash_item else (110, 80, 80), tr, 2, border_radius=4)
        # иконка ведра-урны
        ux, uy = tr.x + 8, tr.y + 7
        pygame.draw.rect(self.screen, (150, 130, 120), (ux, uy + 3, 16, 2))            # крышка
        pygame.draw.polygon(self.screen, (140, 120, 110), [(ux+2, uy+5), (ux+14, uy+5), (ux+12, uy+17), (ux+4, uy+17)])
        pygame.draw.line(self.screen, (90, 75, 68), (ux+6, uy+6), (ux+7, uy+16), 1)
        pygame.draw.line(self.screen, (90, 75, 68), (ux+10, uy+6), (ux+9, uy+16), 1)
        if self.trash_item:
            iid, cnt = self.trash_item
            draw_item_icon(self.screen, iid, tr.x+2, tr.y+2, TILE-4)
            if cnt > 1:
                fc = self.font_s.render(str(cnt), True, WHITE)
                self.screen.blit(fc, (tr.x+TILE-16, tr.y+TILE-16))
        if self.drag_item:
            mx, my = pygame.mouse.get_pos()
            draw_item_icon(self.screen, self.drag_item[0], mx-16, my-16, 32)
            if self.drag_item[1] > 1:
                f = self.font_s.render(str(self.drag_item[1]), True, WHITE)
                self.screen.blit(f, (mx+8, my+8))
        else:
            # тултип при наведении на слот (инвентарь + броня/аксессуары/мусорка/креатив)
            mx, my = pygame.mouse.get_pos()
            hover = self._get_slot_at((mx, my))
            if not hover:
                _, cell_rects, _area = getattr(self, '_creative_ui', (None, [], None)) or (None, [], None)
                for iid2, r2 in cell_rects:
                    if r2.collidepoint((mx, my)):
                        hover = ('creative', iid2); break
            if hover:
                if hover[0] == 'creative':
                    self._draw_tooltip(mx, my, hover[1])
                else:
                    it = self._get_slot_item(*hover)
                    if it: self._draw_tooltip(mx, my, it[0])

    def draw_craft(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,180))
        self.screen.blit(s, (0,0))
        title = self.font_b.render("Крафт", True, WHITE)
        self.screen.blit(title, (WIDTH//2-title.get_width()//2, 30))
        station = self.nearby_station()
        sf = self.font.render(f"Станция: {station if station else '—'}   (колесо — прокрутка)", True, CYAN)
        self.screen.blit(sf, (WIDTH//2-sf.get_width()//2, 80))
        px = WIDTH//2 - 380; py = 120; visible = 12; start = self.craft_scroll
        drawn = 0
        for i, r in enumerate(RECIPES):
            if i < start: continue
            if drawn >= visible: break
            can = self.can_craft(r)
            col = (200,200,200) if can else (100,100,100)
            rect = pygame.Rect(px, py + drawn*46, 760, 42)
            pygame.draw.rect(self.screen, (40,40,60) if can else (30,30,30), rect)
            pygame.draw.rect(self.screen, (100,100,100), rect, 1)
            out_id = r['out'][0]
            draw_item_icon(self.screen, out_id, rect.x+4, rect.y+5, 30)
            f = self.font.render(r['name'], True, col)
            self.screen.blit(f, (rect.x+42, rect.y+5))
            ing = " + ".join(f"{item_name(i)} x{c}" for i,c in r['in'])
            f2 = self.font_s.render(ing, True, (180,180,180) if can else (100,100,100))
            self.screen.blit(f2, (rect.x+42, rect.y+24))
            drawn += 1
        total = len(RECIPES)
        if total > visible:
            bar_x = px + 770; bar_h = visible * 46 - 4
            thumb_h = max(20, int(bar_h * (visible/total)))
            pos = self.craft_scroll / max(1, total - visible)
            pygame.draw.rect(self.screen, (40, 40, 40), (bar_x, py, 8, bar_h))
            pygame.draw.rect(self.screen, (150, 150, 200), (bar_x, py + int((bar_h - thumb_h) * pos), 8, thumb_h))

    def draw_stats(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,180))
        self.screen.blit(s, (0,0))
        title = self.font_b.render("Статистика", True, WHITE)
        self.screen.blit(title, (WIDTH//2-title.get_width()//2, 30))
        set_id, set_bonus = inv.get_set_bonus()
        size_names = {'small':'Маленький','medium':'Средний','large':'Большой'}
        slot_str = f"Слот {self.current_slot+1}" if self.current_slot is not None else "—"
        lines = [
            f"Мир: {size_names.get(self.world_size,'?')} ({WORLD_W}x{WORLD_H}) · {slot_str}",
            f"Уровень: {self.player.level}   XP: {int(self.player.xp)}/{self.player.xp_to_next}",
            f"HP: {int(self.player.hp)}/{self.player.maxhp}   Мана: {int(self.player.mana)}/{self.player.max_mana}",
            f"Добыто блоков: {self.stats['mined']}",
            f"Поставлено блоков: {self.stats['placed']}",
            f"Убито врагов: {self.stats['killed']}",
            f"Боссов убито: {self.stats['bosses']}",
            f"Скрафчено: {self.stats['crafted']}",
            f"Монеты: {money_str()}   PvP-фрагов: {self.pvp_kills}",
            f"Хардмод: {'Да' if self.hardmode else 'Нет'}",
            f"Сет-бонус: {set_bonus['name'] if set_bonus else '—'}",
        ]
        for i, l in enumerate(lines):
            f = self.font.render(l, True, WHITE)
            self.screen.blit(f, (WIDTH//2 - 490, 110 + i*30))
        # достижения (правая колонка)
        ax = WIDTH//2 + 40
        ah = self.font.render(f"Достижения {len(self.achieved)}/{len(ACHIEVEMENTS)}:", True, (255, 215, 0))
        self.screen.blit(ah, (ax, 84))
        for i, a in enumerate(ACHIEVEMENTS):
            done = a['key'] in self.achieved
            mark = "[x]" if done else "[ ]"
            col = (120, 255, 120) if done else (130, 130, 150)
            f = self.font_s.render(f"{mark} {a['name']} — {a['desc']}", True, col)
            self.screen.blit(f, (ax, 110 + i*20))
        # список игроков по сети
        self.stats_kick_rects = []
        if self.net.mode:
            py0 = 470
            ph = self.font.render("Игроки:", True, (150, 200, 255))
            self.screen.blit(ph, (WIDTH//2 - 490, py0 - 24))
            rows = [({'id': 1, 'nick': self.net.nickname + ' (вы)', 'hp': int(self.player.hp),
                      'pvp': self.pvp, 'kills': self.pvp_kills, 'ping': self.net.ping_ms,
                      'host': True})]
            rows += self._net_player_list()
            for i, p in enumerate(rows):
                y = py0 + i*26
                tag = '[хост] ' if p.get('host') else ''
                pvp_s = 'PvP:вкл' if p.get('pvp') else 'PvP:выкл'
                f = self.font_s.render(
                    f"{p.get('nick','?')} {tag}· {pvp_s} · фраги {p.get('kills',0)} · "
                    f"HP {p.get('hp',100)} · {p.get('ping',0)}ms",
                    True, (220, 230, 255))
                self.screen.blit(f, (WIDTH//2 - 490, y))
                if self.net.mode == 'host' and not p.get('host') and p.get('id') != 1:
                    kb = pygame.Rect(WIDTH//2 - 60, y - 2, 70, 20)
                    pygame.draw.rect(self.screen, (160, 50, 50), kb, border_radius=4)
                    kf = self.font_s.render("Кикнуть", True, WHITE)
                    self.screen.blit(kf, (kb.centerx - kf.get_width()//2, kb.centery - kf.get_height()//2))
                    self.stats_kick_rects.append((p['id'], kb))
            if self.net.mode == 'host' and len(rows) > 1:
                hint = self.font_s.render("Кнопка «Кикнуть» удаляет игрока с сервера", True, (255, 150, 150))
                self.screen.blit(hint, (WIDTH//2 + 40, py0))

    def draw_shop(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,180))
        self.screen.blit(s, (0,0))
        title = self.font_b.render(f"Магазин: {self.show_shop.name}", True, WHITE)
        self.screen.blit(title, (WIDTH//2-title.get_width()//2, 30))
        mf = self.font.render(f"Ваши монеты: {money_str()}", True, (255, 215, 0))
        self.screen.blit(mf, (WIDTH//2 - mf.get_width()//2, 88))
        # (предмет, цена в меди-экв., сколько выдают)
        items = [(HEALTH_POTION,25,1),(MANA_POTION,25,1),(TORCH,8,5),
                 (ARROW,20,20),(COPPER_INGOT,20,1),(DYNAMITE,90,1),(BED,45,1)]
        if self.show_shop.kind == 'guide':
            items = [(TORCH,6,5),(PLANKS,12,10),(WOOD_PICK,30,1),(WOOD_SWORD,25,1)]
        py = 120
        for i, (iid, price, cnt) in enumerate(items):
            rect = pygame.Rect(WIDTH//2-300, py + i*50, 600, 44)
            pygame.draw.rect(self.screen, (40,40,60), rect)
            pygame.draw.rect(self.screen, (100,100,100), rect, 1)
            draw_item_icon(self.screen, iid, rect.x+6, rect.y+6, 32)
            can = coin_count() >= price
            f = self.font.render(f"{item_name(iid)}" + (f" x{cnt}" if cnt > 1 else ""), True, WHITE)
            self.screen.blit(f, (rect.x+50, rect.y+6))
            f2 = self.font_s.render(f"{price} мед. — клик, чтобы купить", True, (255,215,0) if can else (150,120,120))
            self.screen.blit(f2, (rect.x+50, rect.y+25))
        # ряд продажи: текущий хотбар
        sell_y = 500
        sx = WIDTH//2 - 10*TILE//2 - 50
        hint = self.font.render("Продажа — кликните предмет:", True, (200, 220, 255))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, sell_y - 30))
        for i in range(10):
            px = sx + i*TILE + i*4
            pygame.draw.rect(self.screen, (30,30,30), (px, sell_y, TILE, TILE))
            pygame.draw.rect(self.screen, (120,150,120), (px, sell_y, TILE, TILE), 2)
            if inv.slots[i]:
                iid, cnt = inv.slots[i]
                draw_item_icon(self.screen, iid, px+2, sell_y+2, TILE-4)
                if cnt > 1:
                    f = self.font_s.render(str(cnt), True, WHITE)
                    self.screen.blit(f, (px+TILE-16, sell_y+TILE-16))
        tip = self.font_s.render("Покупка — клик по товару. Продажа — клик по предмету в ряду ниже. ESC — выход", True, (180,180,200))
        self.screen.blit(tip, (WIDTH//2 - tip.get_width()//2, sell_y + TILE + 12))

    def draw_map(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,220))
        self.screen.blit(s, (0,0))
        title = self.font_b.render(f"Карта мира (M) — {WORLD_W}x{WORLD_H}", True, WHITE)
        self.screen.blit(title, (WIDTH//2-title.get_width()//2, 20))
        mw, mh = 800, 500
        mx0 = WIDTH//2 - mw//2; my0 = 100
        # канвас мира: 1 пиксель на тайл (numpy), обновляется пока карта открыта
        self._map_tick = getattr(self, '_map_tick', 0) + 1
        mc = getattr(self, '_map_canvas', None)
        # с numpy канвас собирается мгновенно — можно часто; без numpy реже,
        # чтобы карта не «съедала» FPS на слабых машинах
        map_interval = 30 if _np is not None else 150
        if mc is None or self._map_tick % map_interval == 0:
            self._map_canvas = build_map_canvas(self.world)
            mc = self._map_canvas
        # вид: зум (px на тайл) + центр в тайлах; по умолчанию весь мир
        fit = min(mw / WORLD_W, mh / WORLD_H)
        zoom = getattr(self, '_map_zoom', 0.0)
        if zoom <= 0.0:
            zoom = self._map_zoom = fit
            self._map_cx = WORLD_W / 2; self._map_cy = WORLD_H / 2
        zoom = self._map_zoom
        cx = self._map_cx; cy = self._map_cy
        half_w = mw / 2 / zoom; half_h = mh / 2 / zoom
        sx0 = 0.0 if WORLD_W <= 2 * half_w else min(max(cx - half_w, 0.0), WORLD_W - 2 * half_w)
        sy0 = 0.0 if WORLD_H <= 2 * half_h else min(max(cy - half_h, 0.0), WORLD_H - 2 * half_h)
        ix0 = int(sx0); iy0 = int(sy0)
        iw = max(1, min(WORLD_W - ix0, int(math.ceil(2 * half_w)))); ih = max(1, min(WORLD_H - iy0, int(math.ceil(2 * half_h))))
        # масштабирование: на уменьшении — smoothscale (антиалиасинг, без «пиксельности»),
        # на увеличении — scale (чёткие тайлы)
        dest_w = max(1, int(iw * zoom)); dest_h = max(1, int(ih * zoom))
        key = (ix0, iy0, iw, ih, dest_w, dest_h)
        scaled = self._map_view if getattr(self, '_map_view_key', None) == key else None
        if scaled is None:
            if dest_w <= iw and dest_h <= ih:
                try: scaled = pygame.transform.smoothscale(mc.subsurface((ix0, iy0, iw, ih)), (dest_w, dest_h))
                except Exception: scaled = pygame.transform.scale(mc.subsurface((ix0, iy0, iw, ih)), (dest_w, dest_h))
            else:
                scaled = pygame.transform.scale(mc.subsurface((ix0, iy0, iw, ih)), (dest_w, dest_h))
            self._map_view_key = key; self._map_view = scaled
        px = mx0 + int((ix0 - sx0) * zoom); py = my0 + int((iy0 - sy0) * zoom)
        # когда мир целиком меньше рамки — центрируем содержимое
        ox = int(max(0.0, (mw - WORLD_W * zoom) / 2))
        oy = int(max(0.0, (mh - WORLD_H * zoom) / 2))
        px += ox; py += oy
        pygame.draw.rect(self.screen, (10, 10, 20), (mx0, my0, mw, mh))
        dx0 = max(px, mx0); dy0 = max(py, my0)
        dx1 = min(px + dest_w, mx0 + mw); dy1 = min(py + dest_h, my0 + mh)
        if dx1 > dx0 and dy1 > dy0:
            self.screen.blit(scaled, (dx0, dy0),
                             area=pygame.Rect(dx0 - px, dy0 - py, dx1 - dx0, dy1 - dy0))
        pygame.draw.rect(self.screen, (100, 100, 140), (mx0, my0, mw, mh), 2)
        # маркеры: игрок, сундуки, удалённые игроки
        def _to_screen(txf, tyf):
            return (mx0 + ox + (txf - sx0) * zoom, my0 + oy + (tyf - sy0) * zoom)
        px2, py2 = _to_screen(self.player.x / TILE, self.player.y / TILE)
        if mx0 <= px2 <= mx0 + mw and my0 <= py2 <= my0 + mh:
            pygame.draw.circle(self.screen, WHITE, (int(px2), int(py2)), 5)
            pygame.draw.circle(self.screen, RED, (int(px2), int(py2)), 3)
        for (cx3, cy3) in self.chests:
            px3, py3 = _to_screen(cx3, cy3)
            if mx0 <= px3 <= mx0 + mw and my0 <= py3 <= my0 + mh:
                pygame.draw.rect(self.screen, YELLOW, (px3 - 1, py3 - 1, 3, 3))
        for rp in self._net_player_list():
            px4, py4 = _to_screen(rp.get('x', 0) / TILE, rp.get('y', 0) / TILE)
            if mx0 <= px4 <= mx0 + mw and my0 <= py4 <= my0 + mh:
                pygame.draw.circle(self.screen, (80, 180, 255), (int(px4), int(py4)), 4)
        hint_text = f"Колесо мыши — зум · зажми ЛКМ и двигай — перетащить · масштаб ×{zoom / fit:.1f}"
        if _np is None:
            hint_text += " · подсказка: pip install numpy — карта станет плавнее"
        hint = self.font_s.render(hint_text, True, (180, 180, 200))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, my0 + mh + 12))

    def _map_zoom_at(self, mouse_pos, factor):
        """Зум колесом; точка под курсором остаётся на месте."""
        mw, mh = 800, 500
        mx0 = WIDTH//2 - mw//2; my0 = 100
        fit = min(mw / WORLD_W, mh / WORLD_H)
        z0 = getattr(self, '_map_zoom', 0.0)
        if z0 <= 0.0: z0 = fit
        z1 = max(fit, min(24.0, z0 * factor))
        if abs(z1 - z0) < 1e-9:
            return
        mx, my = mouse_pos
        wx = self._map_cx + (mx - (mx0 + mw / 2)) / z0
        wy = self._map_cy + (my - (my0 + mh / 2)) / z0
        self._map_zoom = z1
        self._map_cx = wx - (mx - (mx0 + mw / 2)) / z1
        self._map_cy = wy - (my - (my0 + mh / 2)) / z1
        self._clamp_map_view()

    def _map_pan(self, dpx, dpy):
        """Перетаскивание: сдвиг экрана в пикселях → сдвиг центра в тайлах."""
        zoom = getattr(self, '_map_zoom', 0.0) or 1.0
        self._map_cx -= dpx / zoom; self._map_cy -= dpy / zoom
        self._clamp_map_view()

    def _clamp_map_view(self):
        mw, mh = 800, 500
        zoom = getattr(self, '_map_zoom', 0.0) or min(mw / WORLD_W, mh / WORLD_H)
        half_w = mw / 2 / zoom; half_h = mh / 2 / zoom
        if WORLD_W <= 2 * half_w: self._map_cx = WORLD_W / 2
        else: self._map_cx = min(max(self._map_cx, half_w), WORLD_W - half_w)
        if WORLD_H <= 2 * half_h: self._map_cy = WORLD_H / 2
        else: self._map_cy = min(max(self._map_cy, half_h), WORLD_H - half_h)

    def draw_chest(self):
        s = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA); s.fill((0,0,0,200))
        self.screen.blit(s, (0,0))
        mx, my = pygame.mouse.get_pos()
        cw = 5*TILE + 4*4
        cx0 = WIDTH - cw - 40; cy0 = 120
        # --- сундук справа (как в Террарии) ---
        filled = sum(1 for e in self.chest_ui.slots if e)
        title = self.font_b.render(f"Сундук  {filled}/15", True, (255, 225, 120))
        self.screen.blit(title, (cx0 + cw - title.get_width(), cy0 - 36))
        items = self.chest_ui.slots
        for r in range(3):
            for c in range(5):
                x = cx0 + c*(TILE+4); y = cy0 + r*(TILE+4)
                hov = pygame.Rect(x, y, TILE, TILE).collidepoint(mx, my)
                pygame.draw.rect(self.screen, (40,40,40), (x, y, TILE, TILE))
                pygame.draw.rect(self.screen, (220,185,70) if hov else (150,150,50), (x, y, TILE, TILE), 2)
                idx = r*5 + c
                if idx < len(items) and items[idx]:
                    iid, cnt = items[idx]
                    draw_item_icon(self.screen, iid, x+2, y+2, TILE-4)
                    if cnt > 1:
                        f = self.font_s.render(str(cnt), True, WHITE)
                        self.screen.blit(f, (x+TILE-16, y+TILE-16))
        # кнопки «Забрать всё» и «Сложить всё»
        by = cy0 + 3 * (TILE + 4) + 10
        btn_wd = pygame.Rect(cx0, by, cw, 28)          # забрать всё
        btn_dp = pygame.Rect(cx0, by + 34, cw, 28)     # сложить всё
        self._chest_withdraw_rect = btn_wd
        self._chest_deposit_rect = btn_dp
        for btn, label, base, bord in (
                (btn_wd, "Забрать всё", (60, 85, 110), (130, 180, 230)),
                (btn_dp, "Сложить всё", (45, 80, 42), (100, 160, 90))):
            hov = btn.collidepoint(mx, my)
            fill = (base[0] + 30, base[1] + 30, base[2] + 30) if hov else base
            pygame.draw.rect(self.screen, fill, btn, border_radius=6)
            pygame.draw.rect(self.screen, bord, btn, 2, border_radius=6)
            bt = self.font_s.render(label, True, WHITE)
            self.screen.blit(bt, (btn.x + btn.w // 2 - bt.get_width() // 2, btn.y + 7))
        # --- весь инвентарь слева сверху (как в Террарии) ---
        sx, sy = self._inv_origin()
        it = self.font_b.render("Инвентарь", True, WHITE)
        self.screen.blit(it, (sx, sy - 36))
        self._draw_inv_grid(sx, sy)
        hint = self.font_s.render("ЛКМ — взять и перетащить мышью (туда и обратно). ESC — закрыть", True, (200,200,200))
        self.screen.blit(hint, (WIDTH//2-hint.get_width()//2, HEIGHT-40))
        if self.drag_item:
            draw_item_icon(self.screen, self.drag_item[0], mx-16, my-16, 32)
            if self.drag_item[1] > 1:
                f = self.font_s.render(str(self.drag_item[1]), True, WHITE)
                self.screen.blit(f, (mx+4, my+4))

    # ==================== ЭКРАН РЕКОРДОВ ====================
    def _load_leaderboard(self):
        self._lb_rows = leaderboard_load()

    def draw_leaderboard(self):
        self.screen.fill((15, 15, 35))
        title = self.font_menu.render("РЕКОРДЫ МИРОВ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 60))
        rows = getattr(self, '_lb_rows', [])
        if not rows:
            hint = self.font_b.render("Пока пусто — играй, сохраняйся и бей свои результаты!", True, (200, 200, 220))
            self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, 260))
        else:
            size_names = {'small': 'М', 'medium': 'С', 'large': 'Б', 'huge': 'ОГ'}
            head_y = 160
            cols = [(70, '#'), (130, 'Игрок'), (390, 'Счёт'), (510, 'Монеты'),
                    (650, 'Боссы'), (760, 'Дни'), (880, 'Мир'), (960, 'Дата')]
            for cx, txt in cols:
                f = self.font.render(txt, True, (255, 215, 80))
                self.screen.blit(f, (cx, head_y))
            pygame.draw.line(self.screen, (90, 90, 120), (60, head_y + 34), (WIDTH - 60, head_y + 34), 2)
            for i, r in enumerate(rows[:10]):
                y = head_y + 50 + i * 42
                col = (255, 215, 80) if i == 0 else (220, 220, 235)
                vals = [str(i + 1), r.get('name', '?')[:14], str(r.get('score', 0)),
                        str(r.get('coins', 0)), str(r.get('bosses', 0)),
                        str(r.get('days', 1)), size_names.get(r.get('size', ''), '?'),
                        r.get('date', '')]
                for (cx, _), v in zip(cols, vals):
                    f = self.font.render(v, True, col)
                    self.screen.blit(f, (cx, y))
        hint = self.font.render("ESC / Enter — в меню", True, (140, 140, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 60))

    def _handle_leaderboard_event(self, e):
        if e.type == pygame.KEYDOWN and e.key in (pygame.K_ESCAPE, pygame.K_RETURN, pygame.K_SPACE):
            self.state = 'menu'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            self.state = 'menu'

    # ==================== БРАУЗЕР СЕРВЕРОВ ====================
    def _browser_start(self):
        self.browser_recent = settings.recent_servers[:]
        _beacon_rx.start()

    def _browser_stop(self):
        _beacon_rx.stop()

    def _browser_rows(self):
        """LAN-серверы из маяка + недавние (восстановленные из настроек)."""
        rows = []
        for ip, info in _beacon_rx.live():
            rows.append({'ip': f"{ip}:{info.get('port', NET_PORT)}", 'name': info.get('name', ''),
                         'nick': info.get('nick', ''), 'lan': True})
        for ip in self.browser_recent:
            if not any(r['ip'] == ip for r in rows):
                rows.append({'ip': ip, 'name': 'недавний (хост офлайн?)', 'nick': '', 'lan': False})
        return rows

    def _browser_join(self, ip):
        set_msg(f"Подключение к {ip}...")
        self._browser_stop()
        if self.net.start_client(ip):
            self.is_client = True
            self.state = 'play'
            self.current_slot = None
            self._remember_server(ip)
        else:
            set_msg(self.net.status or "Ошибка подключения")

    def _remember_server(self, ip):
        if ip in settings.recent_servers:
            settings.recent_servers.remove(ip)
        settings.recent_servers.insert(0, ip)
        del settings.recent_servers[8:]
        settings.save()

    def draw_browser(self):
        self.screen.fill((15, 15, 35))
        title = self.font_menu.render("БРАУЗЕР СЕРВЕРОВ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 60))
        sub = self.font.render("Серверы в локальной сети / Radmin появляются сами — хост должен быть запущен", True, (160, 200, 160))
        self.screen.blit(sub, (WIDTH//2 - sub.get_width()//2, 140))
        rows = self._browser_rows()
        self.browser_rows = rows
        if not rows:
            hint = self.font_b.render("Ничего не найдено. Запусти хост на другом ПК (или здесь) и подожди пару секунд.", True, (200, 200, 220))
            self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, 300))
        for i, r in enumerate(rows[:10]):
            y = 190 + i * 58
            rect = pygame.Rect(WIDTH//2 - 330, y, 660, 52)
            sel = (i == self.browser_selection)
            pygame.draw.rect(self.screen, (80, 140, 200) if sel else (40, 50, 80), rect, border_radius=8)
            mark = (100, 255, 140) if r['lan'] else (255, 160, 100)
            pygame.draw.circle(self.screen, mark, (rect.x + 24, rect.y + 26), 6)
            t1 = self.font.render(r['name'] or r['ip'], True, WHITE if sel else (210, 210, 230))
            self.screen.blit(t1, (rect.x + 44, rect.y + 5))
            t2 = self.font_s.render(f"{r['ip']}  ·  {r['nick']}" if r['nick'] else r['ip'], True, (170, 180, 200))
            self.screen.blit(t2, (rect.x + 44, rect.y + 30))
        hint = self.font.render("Enter — подключиться · R — обновить · ESC — назад", True, (140, 140, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 60))

    def _handle_browser_event(self, e):
        rows = getattr(self, 'browser_rows', self._browser_rows())
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.browser_selection = (self.browser_selection - 1) % max(1, len(rows))
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.browser_selection = (self.browser_selection + 1) % max(1, len(rows))
            elif e.key == pygame.K_r:
                _beacon_rx.start()  # пересканировать
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                if rows:
                    self._browser_join(rows[min(self.browser_selection, len(rows) - 1)]['ip'])
            elif e.key == pygame.K_ESCAPE:
                self._browser_stop(); self.state = 'menu'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            for i in range(min(len(rows), 10)):
                y = 190 + i * 58
                if pygame.Rect(WIDTH//2 - 330, y, 660, 52).collidepoint(e.pos):
                    if i == self.browser_selection:
                        self._browser_join(rows[i]['ip'])
                    else:
                        self.browser_selection = i
                    break
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 3:
            self._browser_stop(); self.state = 'menu'

    def draw_menu(self):
        self._draw_menu_pano()
        title = self.font_menu.render("MINI TERRARIA", True, (255, 220, 80))
        subtitle = self.font_b.render("HD Extended Plus", True, (200, 200, 220))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 80))
        self.screen.blit(subtitle, (WIDTH//2 - subtitle.get_width()//2, 150))
        # анимированный блок земли: цел → трещины растут → разлетается → снова появляется
        if not hasattr(self, '_menu_dirt'):
            self._menu_dirt = self._make_menu_block()
        BS = 72; bx = WIDTH//2 - BS//2; by = 220 - BS//2
        cyc = (pygame.time.get_ticks() % 6000) / 6000.0
        rng_m = random.Random(11)
        cracks = []
        for _c in range(4):
            pts = [(bx + BS * rng_m.uniform(0.3, 0.7), by + BS * rng_m.uniform(0.25, 0.75))]
            for _s in range(3):
                lx, ly = pts[-1]
                lx += rng_m.uniform(-BS * 0.32, BS * 0.32)
                ly += rng_m.uniform(-BS * 0.32, BS * 0.32)
                pts.append((lx, ly))
            cracks.append(pts)
        def _draw_cracks(cp):
            """Трещины: тёмные ломаные, растущие от центра к краям, cp∈[0,1]."""
            for pts in cracks:
                total = len(pts) - 1
                full = int(cp * total)
                frac = cp * total - full
                for i in range(full):
                    pygame.draw.line(self.screen, (55, 38, 24), pts[i], pts[i + 1], 2)
                if full < total and frac > 0.01:
                    a, b2 = pts[full], pts[full + 1]
                    mid = (a[0] + (b2[0] - a[0]) * frac, a[1] + (b2[1] - a[1]) * frac)
                    pygame.draw.line(self.screen, (55, 38, 24), a, mid, 2)
        _debris = []
        for _d in range(18):
            _debris.append((rng_m.uniform(-1, 1), rng_m.uniform(-1.3, -0.1),
                            rng_m.randint(3, 8),
                            rng_m.choice(((122, 82, 50), (92, 62, 36), (142, 98, 62), (105, 72, 44)))))
        def _draw_debris(t2):
            """Осколки блока: разлетаются и падают с «гравитацией»."""
            for dx0, dy0, sz, col in _debris:
                px = bx + BS / 2 + dx0 * t2 * 95
                py = by + BS / 2 + dy0 * t2 * 95 + 170 * t2 * t2
                if 0 <= px < WIDTH and 0 <= py < HEIGHT:
                    pygame.draw.rect(self.screen, col, (px, py, sz, sz))
        # фазы: трещины → разлом (осколки видны недолго и сразу исчезают) → регенерация → пауза
        if cyc < 0.50:              # фаза 1: блок цел, трещины медленно растут
            self.screen.blit(self._menu_dirt, (bx, by))
            _draw_cracks(cyc / 0.50)
        elif cyc < 0.58:            # фаза 2: дрожит, трещины на максимум, осколки летят
            bp = (cyc - 0.50) / 0.08
            jx = int(2.5 * math.sin(pygame.time.get_ticks() * 0.06))
            jy = int(2.5 * math.cos(pygame.time.get_ticks() * 0.073))
            if bp < 0.45:
                self.screen.blit(self._menu_dirt, (bx + jx, by + jy))
            _draw_cracks(1.0)
            _draw_debris(bp * 1.1)
        elif cyc < 0.64:            # фаза 3: короткий разлёт осколков — и сразу чисто
            _draw_debris(0.9 + (cyc - 0.58) / 0.06 * 0.9)
        elif cyc < 0.72:            # фаза 4: блок снова появляется (растёт из нуля)
            rs = (cyc - 0.64) / 0.08
            size = max(2, int(BS * rs))
            sm = pygame.transform.scale(self._menu_dirt, (size, size))
            self.screen.blit(sm, (WIDTH//2 - size//2, 220 - size//2))
        # фаза 5 (0.72–1.0): блок цел, без трещин и осколков — эффект сломан давно исчез
        for i, item in enumerate(self.menu_items):
            y = 300 + i * 65
            rect = pygame.Rect(WIDTH//2 - 200, y - 20, 400, 52)
            selected = (i == self.menu_selection)
            bg = (80, 140, 200) if selected else (40, 50, 80)
            pygame.draw.rect(self.screen, bg, rect, border_radius=8)
            f = self.font_b.render(item, True, (255,255,255) if selected else (200,200,200))
            self.screen.blit(f, (WIDTH//2 - f.get_width()//2, y - 4))

    def _build_menu_fg(self):
        """Статичный передний план меню: горы, лес, полоса земли, виньетки (небо — динамическое)."""
        p = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        rng = random.Random(7)
        for col, base, hmax, step in (  # три слоя гор
                ((78, 62, 116), 600, 190, 130), ((54, 50, 96), 650, 140, 95), ((38, 38, 70), 700, 100, 72)):
            x = -step
            while x < WIDTH + step:
                hh = rng.randint(int(hmax * 0.4), hmax)
                pygame.draw.polygon(p, col, [(x, base), (x + step // 2, base - hh), (x + step, base)])
                x += step
        for _ in range(80):  # силуэты леса
            tx = rng.randint(0, WIDTH); ty = rng.randint(690, 726)
            r = rng.randint(13, 26)
            pygame.draw.circle(p, (26, 42, 28), (tx, ty), r)
            pygame.draw.rect(p, (22, 30, 22), (tx - 2, ty, 4, 28))
        try:  # полоса земли из настоящих блоков игры
            gb = get_block_surface(GRASS, BLOCKS[GRASS]['color'], variant=0)
            db = get_block_surface(DIRT, BLOCKS[DIRT]['color'], variant=1)
            stone_b = get_block_surface(STONE, BLOCKS[STONE]['color'], variant=2)
            for row in range(4):
                tile = gb if row == 0 else (db if row < 3 else stone_b)
                for x in range(0, WIDTH, TILE):
                    p.blit(tile, (x, HEIGHT - (4 - row) * TILE))
        except Exception:
            pass
        # виньетка сверху и снизу для читаемости текста (мягкая, чтобы блоки читались)
        for i in range(130):
            pygame.draw.line(p, (10, 8, 24, int(120 * (1 - i / 130))), (0, i), (WIDTH, i))
        for i in range(90):
            pygame.draw.line(p, (10, 8, 24, int(80 * (i / 90))), (0, HEIGHT - 90 + i), (WIDTH, HEIGHT - 90 + i))
        return p

    def _draw_menu_pano(self):
        """Фон главного меню: живой цикл дня и ночи, как в меню Террарии."""
        if not hasattr(self, '_menu_fg'):
            self._menu_fg = self._build_menu_fg()
            rng = random.Random(15)
            self._menu_stars = [(rng.randint(0, WIDTH - 1), rng.randint(0, 380), rng.choice((1, 1, 1, 2)))
                                for _ in range(120)]
            self._menu_flies = [(rng.randint(40, WIDTH - 40), rng.randint(600, 720),
                                 rng.uniform(0, 6.28), rng.uniform(0.5, 1.4)) for _ in range(26)]
            self._menu_sky = None; self._menu_sky_key = None
        t = pygame.time.get_ticks() * 0.001
        f = (t / 150.0) % 1.0  # полный цикл дня/ночи ~2.5 минуты
        sky, horizon = _sky_palette(f)
        nightness = _nightness(f)
        # градиент неба — кэш по квантованному цвету
        sky_q = tuple(c // 8 * 8 for c in sky); hor_q = tuple(c // 8 * 8 for c in horizon)
        if (sky_q, hor_q) != self._menu_sky_key:
            self._menu_sky_key = (sky_q, hor_q)
            self._menu_sky = pygame.Surface((WIDTH, HEIGHT))
            for i in range(HEIGHT):
                tt = i / HEIGHT
                c = (int(sky_q[0]*(1-tt) + hor_q[0]*tt), int(sky_q[1]*(1-tt) + hor_q[1]*tt), int(sky_q[2]*(1-tt) + hor_q[2]*tt))
                pygame.draw.line(self._menu_sky, c, (0, i), (WIDTH, i))
        self.screen.blit(self._menu_sky, (0, 0))
        # звёзды проявляются к ночи и мерцают
        if nightness > 0.05:
            for sx2, sy2, sr in self._menu_stars:
                tw = 0.55 + 0.45 * math.sin(t * 2 + sx2 * 0.7)
                b = int((150 + 105 * tw) * nightness)
                if b > 8:
                    pygame.draw.circle(self.screen, (b, b, min(255, b + 40)), (sx2, sy2), sr)
        # солнце и луна движутся по дуге (формулы как в игре)
        if f < 0.58 or f >= 0.94:
            p_sun = ((f - 0.94) % 1.0) / 0.64
            sx3 = int(-40 + (WIDTH + 80) * p_sun)
            sy3 = int(470 - math.sin(math.pi * p_sun) * 370)
            pygame.draw.circle(self.screen, (255, 200, 60), (sx3, sy3), 38)
            pygame.draw.circle(self.screen, (255, 240, 120), (sx3, sy3), 28)
            pygame.draw.circle(self.screen, (255, 255, 210), (sx3, sy3), 17)
        if 0.58 <= f < 0.94:
            p_m = (f - 0.58) / 0.36
            mx2 = int(-30 + (WIDTH + 60) * p_m)
            my2 = int(450 - math.sin(math.pi * p_m) * 350)
            pygame.draw.circle(self.screen, (170, 180, 205), (mx2, my2), 34)
            pygame.draw.circle(self.screen, (205, 210, 228), (mx2, my2), 27)
            try:
                skyc = self._menu_sky.get_at((min(WIDTH - 1, max(0, mx2)), min(HEIGHT - 1, max(0, my2))))[:3]
            except Exception:
                skyc = (12, 16, 44)
            pygame.draw.circle(self.screen, skyc, (mx2 + 12, my2 - 10), 21)
        # медленные облака двумя слоями (днём тёплые, ночью тёмные)
        c_cloud = _mix((255, 205, 180), (70, 75, 105), nightness)
        for speed, y_base, scale in ((14, 150, 1.0), (26, 260, 0.7)):
            off = (t * speed) % (WIDTH + 300) - 150
            for k in range(-1, 5):
                cx2 = k * 260 - off * 0.5
                cy2 = y_base + (k * 53) % 70
                for dxo, dyo, rr in ((0, 0, 30 * scale), (26 * scale, 4, 24 * scale), (-26 * scale, 5, 22 * scale)):
                    pygame.draw.circle(self.screen, c_cloud, (int(cx2 + dxo), int(cy2 + dyo)), int(rr))
        # передний план: горы, лес, земля, виньетки
        self.screen.blit(self._menu_fg, (0, 0))
        # светлячки над лесом — только ночью
        if nightness > 0.12:
            for fx, fy, ph, sp in self._menu_flies:
                px2 = fx + math.sin(t * sp + ph) * 26
                py2 = fy + math.cos(t * sp * 0.8 + ph) * 12
                a = int((140 + 100 * math.sin(t * 3 + ph)) * nightness)
                s = pygame.Surface((6, 6), pygame.SRCALPHA)
                pygame.draw.circle(s, (255, 230, 140, a), (3, 3), 2)
                self.screen.blit(s, (int(px2), int(py2)))

    def _make_menu_block(self):
        """Детализированный блок земли для меню: градиент, крапинки, камешки, фаска."""
        BS = 72
        s = pygame.Surface((BS, BS))
        rng = random.Random(42)
        top_c, bot_c = (128, 88, 56), (98, 64, 38)
        for yy in range(BS):  # вертикальный градиент почвы
            k = yy / (BS - 1)
            col = (int(top_c[0] + (bot_c[0]-top_c[0])*k),
                   int(top_c[1] + (bot_c[1]-top_c[1])*k),
                   int(top_c[2] + (bot_c[2]-top_c[2])*k))
            pygame.draw.line(s, col, (0, yy), (BS, yy))
        for _ in range(90):  # крапинки темнее/светлее
            px, py = rng.randint(0, BS-3), rng.randint(0, BS-3)
            c = rng.choice(((88, 56, 32), (112, 76, 46), (145, 104, 68), (80, 52, 30)))
            pygame.draw.rect(s, c, (px, py, rng.randint(1, 3), rng.randint(1, 2)))
        for _ in range(4):  # камешки с бликом
            px, py = rng.randint(6, BS-14), rng.randint(6, BS-14)
            rr = rng.randint(4, 7)
            pygame.draw.circle(s, (135, 130, 122), (px, py), rr)
            pygame.draw.circle(s, (168, 164, 155), (px - rr//3, py - rr//3), max(1, rr//2))
            pygame.draw.circle(s, (105, 100, 92), (px, py), rr, 1)
        for yy in (14, 34, 54):  # тонкие борозды почвы
            px = rng.randint(2, 8)
            pygame.draw.line(s, (84, 54, 32), (px, yy + rng.randint(0, 4)), (px + rng.randint(30, 58), yy + rng.randint(-4, 4)), 2)
        # фаска: светлый верх/лево, тёмный низ/право — объём блока
        pygame.draw.line(s, (165, 120, 80), (0, 0), (BS-1, 0), 2)
        pygame.draw.line(s, (165, 120, 80), (0, 0), (0, BS-1), 2)
        pygame.draw.line(s, (66, 42, 24), (0, BS-1), (BS-1, BS-1), 3)
        pygame.draw.line(s, (66, 42, 24), (BS-1, 0), (BS-1, BS-1), 3)
        pygame.draw.rect(s, (60, 38, 22), (0, 0, BS, BS), 1)
        return s

    def draw_multiplayer(self):
        self.screen.fill((15, 15, 35))
        title = self.font_menu.render("МУЛЬТИПЛЕЕР", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 36))

        radmin_ip = _get_radmin_ip()
        all_ips = _get_local_ips()[:3]
        if radmin_ip:
            sub = self.font.render(f"Radmin VPN: {radmin_ip}  ·  порт {self.net.port}", True, (100, 255, 140))
        else:
            sub = self.font.render(f"Radmin не найден · порт {self.net.port} · IP: {', '.join(all_ips)}", True, (255, 160, 100))
        self.screen.blit(sub, (WIDTH//2 - sub.get_width()//2, 100))

        for i, item in enumerate(self.mp_items):
            y = 165 + i * 52
            rect = pygame.Rect(WIDTH//2 - 220, y - 14, 440, 44)
            selected = (i == self.mp_selection)
            pygame.draw.rect(self.screen, (80, 140, 200) if selected else (40, 50, 80), rect, border_radius=8)
            pygame.draw.rect(self.screen, (120, 180, 240) if selected else (80, 80, 100), rect, 2, border_radius=8)
            f = self.font_b.render(item, True, WHITE if selected else (200, 200, 200))
            self.screen.blit(f, (WIDTH//2 - f.get_width()//2, y - 8))

        nick_rect = pygame.Rect(WIDTH//2 - 220, 390, 440, 36)
        pygame.draw.rect(self.screen, (30, 40, 60), nick_rect, border_radius=6)
        pygame.draw.rect(self.screen, (255, 200, 80) if self.nick_typing else (80, 80, 100), nick_rect, 2, border_radius=6)
        nick_label = self.font.render(f"Ник: {self.net.nickname}", True, WHITE)
        self.screen.blit(nick_label, (nick_rect.x + 16, nick_rect.y + 6))

        # подставить Radmin IP по умолчанию, если поле пустое/localhost
        ip_rect = pygame.Rect(WIDTH//2 - 220, 435, 440, 36)
        pygame.draw.rect(self.screen, (30, 40, 60), ip_rect, border_radius=6)
        pygame.draw.rect(self.screen, (100, 200, 255) if self.join_typing else (80, 80, 100), ip_rect, 2, border_radius=6)
        ip_label = self.font.render(f"IP друга: {self.join_ip}", True, WHITE)
        self.screen.blit(ip_label, (ip_rect.x + 16, ip_rect.y + 6))

        if self.nick_typing:
            tip = self.font_s.render("Ник · Enter — готово", True, (255, 220, 120))
        elif self.join_typing:
            tip = self.font_s.render("Вставьте Radmin-IP хоста (26.x.x.x) или 26.x.x.x:25565", True, (180, 220, 255))
        elif radmin_ip:
            tip = self.font_s.render(f"Вы хост? Скажите другу: {radmin_ip}:{self.net.port}", True, (120, 255, 160))
        else:
            tip = self.font_s.render("Откройте Radmin VPN → одна сеть с другом → IP станет 26.x.x.x", True, (255, 180, 120))
        self.screen.blit(tip, (WIDTH//2 - tip.get_width()//2, 485))

        if self.net.status:
            st = self.font.render(self.net.status, True, (255, 200, 100))
            self.screen.blit(st, (WIDTH//2 - st.get_width()//2, 520))

        steps = [
            "1. Оба ставите Radmin VPN и вступаете в ОДНУ сеть",
            "2. Хост: Мультиплеер → Создать хост (запомните IP 26.x.x.x)",
            "3. Друг: вводит этот IP (или IP:25565) → Подключиться",
            "4. В Windows разрешите игру в брандмауэре, если спросит",
            f"5. Лимит: до {MAX_PLAYERS} игроков · чат: /help /pvp /list /kick <ник>",
        ]
        for i, line in enumerate(steps):
            h = self.font_s.render(line, True, (150, 160, 180))
            self.screen.blit(h, (WIDTH//2 - h.get_width()//2, 555 + i * 22))

    def draw_settings(self):
        self.screen.fill((15, 15, 35))
        title = self.font_b.render("НАСТРОЙКИ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 30))
        base_y = 100
        for i, action in enumerate(self.settings_actions):
            y = base_y + i * 40
            if y > HEIGHT - 60: break
            rect = pygame.Rect(WIDTH//2 - 350, y - 14, 700, 34)
            selected = (i == self.settings_selection)
            pygame.draw.rect(self.screen, (60, 80, 120) if selected else (30, 35, 55), rect, border_radius=4)
            if action == 'back': label = "← Вернуться в меню"
            elif action == 'volume': label = "Громкость"
            elif action == 'ui_scale': label = "Масштаб UI"
            elif action == 'particle_quality': label = "Частицы"
            elif action == 'light_quality': label = "Качество света"
            elif action == 'render_distance': label = "Дальность прорисовки"
            else: label = BINDING_LABELS.get(action, action)
            f = self.font.render(label, True, (255,255,255) if selected else (200,200,200))
            self.screen.blit(f, (rect.x + 15, rect.y + 8))
            if action == 'volume': v = f"{int(settings.volume*100)}%"
            elif action == 'ui_scale': v = f"{settings.ui_scale}x"
            elif action == 'particle_quality': v = Settings.QUALITY_LABELS.get(settings.particle_quality, '?')
            elif action == 'light_quality': v = Settings.LIGHT_LABELS.get(settings.light_quality, '?')
            elif action == 'render_distance': v = Settings.DIST_LABELS.get(settings.render_distance, '?')
            elif action == 'back': v = ""
            elif self.waiting_for_key == action: v = "[ нажмите клавишу ]"
            else: v = settings.key_name(action)
            if action in ('volume', 'ui_scale'):
                # кнопки − / + вокруг значения (как в терминальных настройках)
                mb = pygame.Rect(rect.right - 186, rect.y + 6, 24, 22)
                pb = pygame.Rect(rect.right - 28, rect.y + 6, 24, 22)
                for box, lab in ((mb, '-'), (pb, '+')):
                    pygame.draw.rect(self.screen, (45, 55, 85), box, border_radius=3)
                    pygame.draw.rect(self.screen, (70, 85, 125), box, 1, border_radius=3)
                    lf = self.font.render(lab, True, (235, 235, 235))
                    self.screen.blit(lf, (box.centerx - lf.get_width()//2, box.centery - lf.get_height()//2))
                vf = self.font.render(v, True, (255, 220, 80) if selected else (180,180,180))
                self.screen.blit(vf, (rect.right - 107 - vf.get_width()//2, rect.y + 8))
            else:
                vf = self.font.render(v, True, (255, 220, 80) if selected else (180,180,180))
                self.screen.blit(vf, (rect.right - vf.get_width() - 15, rect.y + 8))

    def _settings_step(self, action, sign):
        """Изменение числовой настройки кнопками −/+ или стрелками ←/→."""
        if action == 'volume':
            settings.volume = max(0.0, min(1.0, round(settings.volume + sign * 0.1, 2)))
            sounds.set_volume(settings.volume); settings.save()
        elif action == 'ui_scale':
            settings.ui_scale = max(0.75, min(2.0, round(settings.ui_scale + sign * 0.25, 2)))
            settings.save()

    def draw_controls(self):
        self.screen.fill((15, 15, 35))
        title = self.font_b.render("УПРАВЛЕНИЕ", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 30))
        y = 120
        for i, action in enumerate(BINDING_LABELS.keys()):
            idx = i - self.controls_scroll
            if idx < 0 or idx > 14: continue
            yy = y + idx * 32
            f1 = self.font.render(BINDING_LABELS[action], True, (220, 220, 220))
            f2 = self.font.render(settings.key_name(action), True, (255, 220, 80))
            self.screen.blit(f1, (WIDTH//2 - 380, yy)); self.screen.blit(f2, (WIDTH//2 + 200, yy))

    def _handle_pause_event(self, e):
        if e.type == pygame.KEYDOWN:
            if e.key in (pygame.K_UP, pygame.K_w):
                self.pause_selection = (self.pause_selection - 1) % len(self.pause_items)
            elif e.key in (pygame.K_DOWN, pygame.K_s):
                self.pause_selection = (self.pause_selection + 1) % len(self.pause_items)
            elif e.key in (pygame.K_RETURN, pygame.K_SPACE):
                self._pause_activate(self.pause_selection)
            elif e.key == pygame.K_ESCAPE or e.key == settings.key('pause'):
                self.state = 'play'
        elif e.type == pygame.MOUSEBUTTONDOWN and e.button == 1:
            mx, my = e.pos
            for i in range(len(self.pause_items)):
                y = 240 + i * 58
                if pygame.Rect(WIDTH//2 - 200, y - 18, 400, 48).collidepoint(mx, my):
                    self.pause_selection = i
                    self._pause_activate(i)
                    break
        elif e.type == pygame.MOUSEMOTION:
            mx, my = e.pos
            for i in range(len(self.pause_items)):
                y = 240 + i * 58
                if pygame.Rect(WIDTH//2 - 200, y - 18, 400, 48).collidepoint(mx, my):
                    self.pause_selection = i
                    break

    def _pause_activate(self, i):
        item = self.pause_items[i]
        if item == 'Продолжить':
            self.state = 'play'
        elif item == 'Сохранить':
            self.save(silent=False)
        elif item == 'Настройки':
            self.settings_from_pause = True
            self.state = 'settings'
            self.settings_selection = 0
            self.waiting_for_key = None
        elif item == 'Главное меню':
            if self.current_slot is not None and not self.is_client:
                self.save(silent=True)
            self.net.stop()
            self.is_client = False
            # музыку не глушим — run-loop плавно сведёт биом-тему в тему меню
            self.show_inv = False; self._trash_discard()
            self.show_craft = False
            self.show_stats = False
            self.show_shop = None
            self.show_map = False
            self.chest_ui = None
            self.state = 'menu'
            self.menu_selection = 0
            set_msg("Прогресс сохранён" if self.current_slot is not None else "Выход в меню")
        elif item == 'Выход':
            self._safe_quit()

    def draw_pause(self):
        # затемнение поверх игрового кадра
        overlay = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 160))
        self.screen.blit(overlay, (0, 0))
        title = self.font_menu.render("ПАУЗА", True, (255, 220, 80))
        self.screen.blit(title, (WIDTH//2 - title.get_width()//2, 120))
        for i, item in enumerate(self.pause_items):
            y = 240 + i * 58
            rect = pygame.Rect(WIDTH//2 - 200, y - 18, 400, 48)
            selected = (i == self.pause_selection)
            bg = (80, 140, 200) if selected else (40, 50, 80)
            pygame.draw.rect(self.screen, bg, rect, border_radius=8)
            pygame.draw.rect(self.screen, (120, 180, 240) if selected else (80, 80, 100), rect, 2, border_radius=8)
            f = self.font_b.render(item, True, (255, 255, 255) if selected else (200, 200, 200))
            self.screen.blit(f, (WIDTH//2 - f.get_width()//2, y))
        hint = self.font_s.render("↑↓ выбор · Enter — подтвердить · Esc — продолжить", True, (160, 160, 160))
        self.screen.blit(hint, (WIDTH//2 - hint.get_width()//2, HEIGHT - 40))

    def _safe_quit(self):
        """Сохранение при выходе + защита от краша."""
        try:
            if self.state in ('play', 'pause') and self.current_slot is not None and not self.is_client:
                self.save(silent=True)
            settings.save()
            self.net.stop()
        except Exception:
            pass
        pygame.quit()
        sys.exit()

    def run(self):
        # Фиксированный шаг: тики игры всегда 120/сек независимо от FPS рендера.
        # На слабой машине рендер падает, а скорость игры остаётся правильной;
        # после лага/сна время не «догоняем» (MAX_DT), чтобы не было рывка.
        FIXED_DT = 1.0 / TICK_RATE
        MAX_DT = 0.1
        acc = 0.0
        prev = time.perf_counter()
        while True:
            for e in pygame.event.get():
                if e.type == pygame.QUIT:
                    self._safe_quit()
                self.handle_event(e)
            now = time.perf_counter()
            acc += now - prev; prev = now
            if acc > MAX_DT: acc = MAX_DT
            steps = 0
            while acc >= FIXED_DT and steps < 8:
                acc -= FIXED_DT
                steps += 1
                if self.state == 'play': self.update()
            # саундтрек меню (как в террарии — своя тема вне игры)
            if self.state in ('menu', 'slots', 'size_select', 'mode_select', 'settings',
                              'controls', 'multiplayer', 'leaderboard', 'browser'):
                try: music.update('menu')
                except Exception: pass
            if self.state == 'menu': self.draw_menu()
            elif self.state == 'slots': self.draw_slot_menu()
            elif self.state == 'size_select': self.draw_size_menu()
            elif self.state == 'mode_select': self.draw_mode_menu()
            elif self.state == 'settings': self.draw_settings()
            elif self.state == 'controls': self.draw_controls()
            elif self.state == 'multiplayer': self.draw_multiplayer()
            elif self.state == 'leaderboard': self.draw_leaderboard()
            elif self.state == 'browser': self.draw_browser()
            elif self.state == 'pause':
                self.draw()
                self.draw_pause()
            else:
                self.draw()
            pygame.display.flip()
            self.clock.tick(FPS)

GAME = None; inv = None; settings = None
def set_msg(m):
    if GAME: GAME.msg = m; GAME.msg_timer = 360
def add_float(x, y, text, color):
    if GAME: GAME.floats.append(FloatText(x, y, text, color))

if __name__ == '__main__':
    inv = Inventory(50)
    settings = Settings()
    try:
        sounds.set_volume(settings.volume)
        music.set_volume(settings.volume)
    except Exception:
        pass
    GAME = Game()
    GAME.run()
