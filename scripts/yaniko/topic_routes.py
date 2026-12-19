"""Read-only Discord topic routing and operator-owned source policy."""
from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class Route:
    id: str
    pattern: re.Pattern
    sources: str
    instruction: str
    scope: re.Pattern | None = None


def route(id, pattern, sources, instruction, *, scope=None):
    return Route(id, re.compile(pattern, re.I), sources, instruction, scope)


LOL = re.compile(r'\b(?:LCK(?:\s+CL)?|LPL|LEC|LCS|LCP|CBLOL|Worlds|MSI|T1|HLE|BLG|TES)\b|'
                 r'롤드컵|(?<!시나몬\s)(?<!스시\s)(?<!김밥\s)(?<!계란\s)(?<![가-힣])롤(?![가-힣])'
                 r'(?!\s*(?:케이크|빵|휴지|스크린|빗|매트|커튼|브러시|종이|테이프|스시|김밥))|'
                 r'월즈|퍼스트\s*스탠드|(?:롤|LoL)\s*(?:e\s*스포츠|이\s*스포츠|프로)|젠지|디플러스|페이커|쵸비', re.I)
NBA = re.compile(r'\b(?:NBA|Lakers|Celtics|Warriors|Nuggets)\b|느바|미국\s*프로\s*농구|레이커스|셀틱스|골든스테이트|워리어스|너기츠|르브론|웸반야마|요키치', re.I)
MLB = re.compile(r'\b(?:MLB|Dodgers|Yankees|Ohtani)\b|메이저\s*리그|미국\s*프로\s*야구|다저스|양키스|레드\s*삭스|오타니|애런\s*저지', re.I)
SPORT_SCOPES = (LOL, NBA, MLB)
SCHEDULE = (r'경기\s*(?:일정|시간|언제|있|몇\s*(?:시|개))|(?:오늘|내일|다음)\s*경기|일정|'
            r'시즌\s*(?:시작|개막)|개막일|대진표|\b(?:schedule|fixtures?)\b')
RESULT = r'경기\s*결과|결과|스코어|우승|누가\s*(?:이겼|이김)|몇\s*대\s*몇|\b(?:scores?|results?)\b'
STANDINGS = r'순위(?:표)?|리그\s*전적|디비전|와일드\s*카드\s*경쟁|\bstandings\b'
ROSTER = r'로스터|선수\s*명단|라인업|트레이드|영입|이적|FA\b|계약|재계약|스토브\s*리그|\b(?:rosters?|transactions?)\b'
INJURY = r'부상|결장|출전\s*(?:가능|여부)|부상자\s*명단|\b(?:injury|injured)\b'
STATS = r'기록|스탯|성적|박스\s*스코어|\b(?:stats|box\s+score)\b'
LOL_GCD = 'competitiveops.riotgames.com/en-US/library?GAME=lol의 GCD · 구단 공식 발표'
LOL_MATCHES = 'lolesports.com/ko-KR · 대상 리그/대회 공식 경기 페이지'
LOL_ASSESSMENT = 'lol_assessment'
NBA_MATCHES = 'nba.com/games · 공식 경기 박스스코어'
MLB_MATCHES = 'mlb.com/scores · MLB Stats API · 공식 Gameday'


ROUTES = (
    route('travel_plan', r'(?=.*(?:숙박|호텔|료칸|온천))(?=.*(?:일정|비용|예산|예약|교통비))'
          r'.*?(?:여행|여정|첫\s*날|둘째\s*날|일정)',
          '숙소 공식 예약·접근 안내 · 교통 운영사 · 네이버 항공권',
          '출발·귀국 날짜, 인원, 공항, 숙소를 먼저 고정하고 생략 조건을 결론에 표시한다. 출발 맥락이 없는 한국어 해외여행 요청은 필요하면 서울·성인 1명으로 가정한다. '
          '표기가 애매한 숙소·지명은 현지어 이름과 주소를 공식 출처에서 대조하고, 해당 숙소의 공식 접근 안내와 예약 페이지를 먼저 확인한다. '
          '첫 숙소의 체크인·석식 마감과 예약제 송영 또는 막차 시각을 먼저 확인해 거꾸로 도착 허용 시각을 계산한다. '
          '착륙 시각에 입국·수하물·렌터카 픽업 또는 환승 여유를 더해 연결 가능한 왕복편만 추천한다. '
          '도착 공항이나 출발지가 바뀌면(예: 하네다↔나리타, 김포↔인천) 이전 공항의 육상 이동 거리·시간을 재사용하지 말고 마감 충족 여부를 다시 검증한다. '
          '당일 연결이 검증되지 않았으면 첫 문단에 밝히고 숙박 순서 변경이나 렌터카·예약 택시 같은 조건부 대안을 제시한다. '
          '총 숙박 박수를 출발·귀국 날짜로 정확히 세어 마지막 밤까지 채우고, 2박 이상 귀국편을 익일로 쓰지 않는다. 추가로 제안한 숙박은 가정이라고 밝힌다. '
          '시간표를 확인하지 못한 환승에는 임의의 시각을 넣지 않는다. 추천 일정에 맞지 않는 도착편 운임은 참고 비교로만 밝히고 추천안 소계에서 제외한다. '
          '제약과 비용이 큰 숙소·항공을 먼저 확인하고, 교통·도시 숙박은 독립적으로 조회한다. 항공권이 생략된 해외 일정에도 양방향 시각과 비용을 포함하고, '
          '한국 출발 국제선은 네이버 왕복 페이지를 web_extract 단독 호출로 조회한다. flight.naver.com/flights/international/출발:city-도착:city-YYYYMMDD/도착:city-출발:city-YYYYMMDD 형식에 IATA 코드와 실제 날짜를 넣는다. 공항 코드에는 :airport를 쓴다. '
          '시간표만 확인한 편은 좌석·운임 미확인이라고 쓴다. '
          '숙소는 정확한 체크인·아웃·인원 기준의 재고·요금을 확인하고, 실패 시 판매 여부와 다른 날짜·인원의 참고가를 분리한다. '
          '대중교통+송영과 렌터카를 비교할 때 공항·역 환승, 예약, 주행·반납, 보험·유류·통행료·주차·계절 장비까지 본다. 대안끼리 중복 합산하지 않는다. '
          '실제 조회가·공시 기본가·예산 추정·미확인을 분리하고 1인·객실·차량 및 통화를 적는다. 짧은 답도 항공·숙박·이동 항목별 금액 또는 확인 상태를 한 줄씩 제시한다. '
          '필수 금액이나 환율이 비면 계산된 소계와 별도 항목을 표시하고 근거 없는 총액으로 합치지 않는다. '
          '추천 동선과 실패 시 대안, 확인 시각, 공식 예약 링크와 예약 순서를 제시한다. 짧은 요청도 핵심 일정·비용·제약을 유지하고 간결하게 답한다.'),
    route('road_trip',
          r'(?:(?:\bSA\b|\bPA\b|휴게소|미치노에키|중간에?\s*(?:들릴|쉬|먹|밥|점심|휴식)|경유(?:지|할)?|드라이브\s*(?:코스|루트)).{0,80}(?:렌터카|자차|드라이브|고속도로|국도|오갈\s*때|왕복|운전)|'
          r'(?:렌터카|자차|드라이브|고속도로|국도|오갈\s*때|왕복|운전).{0,80}(?:\bSA\b|\bPA\b|휴게소|미치노에키|중간에?\s*(?:들릴|쉬|먹|밥|점심|휴식)|경유(?:지|할)?|코스|루트))',
          '도로 운영사(NEXCO·한국도로공사) · 공식 SA/PA·미치노에키 안내 · geocode_place · get_route',
          '먼저 숙소·지자체·도로 운영사의 권장 진입로와 진출 IC를 찾아 기본 루트를 정한다. 출발지가 도시 단위면 가정한 기준점을 밝힌다. '
          '실제로 경쟁하는 루트가 있으면 IC·JCT·주요 경유지로 구분한다. 길찾기가 한 가지만 반환하면 공식 노선도나 경유점을 이용해 대안을 확인한다. '
          '휴게소가 진출 IC 전에 해당 방향에서 접근 가능한지 도로 운영사 안내로 대조한다. get_route의 후보별 경로선 거리와 거리 진행률은 검산에 쓴다. '
          '식사 후보는 여러 경로의 분기 전에 공통으로 들를 수 있는 곳부터 고른다. 출발 후 대략 언제 만나는지와 자연스러운 진입을 본다. '
          '특정 분기 전용·우회·목적지 직전인 곳은 이용하는 경로와 조건을 명시한다. '
          '왕복이면 실제 운행 방향별 이름·영업시간·대표 음식을 확인한다. 갈 때·올 때를 무조건 하행·상행으로 가정하지 않는다. '
          '해외·일본 지명과 시설명은 확인한 현지어 표기와 검색으로 검증한 한국어 독음(예: 談合坂=단고자카)만 쓰며 한자 독음을 추측하지 않는다. '
          '지도는 확인된 경로와 후보만 표시한다. 경로 일부를 검증하지 못하면 확인된 구간과 미확인 범위를 텍스트로 알려준다.'),
    route('flight_status', r'(?:항공편|비행기|편명|[A-Z]{2}[ -]?\d{2,4})[^\n]{0,20}(?:지연|결항|운항\s*상태|게이트|도착했)|\bflight\s+status\b',
          'airport.kr · 요청한 공항 운항판과 항공사', '편명·날짜·공항을 맞추고 예정·예상·실제 시각과 공동운항을 구분한다.'),
    route('flight_fare', r'항공권|비행기\s*(?:표|값)|항공료|\bairfares?\b',
          '네이버 항공권 · 항공사 공식 운임', '항공권 중심 질문은 일반 검색보다 네이버 항공권 왕복 URL의 web_extract 단독 호출을 먼저 한 번 한다. '
          '두 날짜와 도시/공항 코드를 넣는다. 예: https://flight.naver.com/flights/international/SEL:city-TYO:city-20261203/TYO:city-SEL:city-20261206?adult=1&isDirect=true&fareType=Y (코드·날짜·조건은 요청에 맞게 바꾼다). '
          '월 없이 N일 출발·M일 귀국이라고 하면 N·M은 해당 달의 일자다. 한국시간 기준 가장 가까운 미래 일정으로 조회하고 가정을 밝힌다. 한국만 지정하면 서울 전체 공항을 우선 조회하고 범위를 밝힌다. '
          '요청이 모호하면 성인 1명·일반석을 가정한다. 직항 우선으로 보되 사용자가 경유나 다른 조건을 지정하면 따른다. '
          '표 한 행에 양방향 공항·시간·항공사와 1인 왕복 표시가를 함께 적고, 카드 한정 운임·포인트·수하물 조건은 구분한다. '
          '결제수단 제한 없는 가격을 먼저 비교한다. 운임별 수하물과 분리 발권은 해당 상품에서 확인된 경우에만 명시한다. '
          '체류 기간을 요청하지 않으면 날짜만 쓰고, 가격 추세는 검색 화면에 표시된 집계 기간과 비교 기준을 유지한다. '
          '왕복 목록 확인 실패 시 같은 일정의 다른 왕복 소스를 조회하고, 끝내 확보하지 못하면 네이버 왕복 검색 링크와 미확인 상태를 제공한다. 편도나 노선 최저가를 왕복 요금으로 쓰지 않는다.'),
    route('airport_transfer', r'공항\s*(?:가는\s*법|이동|리무진|버스|철도)|공항철도',
          'airport.kr · arex.or.kr · 공항버스 운영사', '터미널·방향·운행일·승차장과 첫차·막차를 맞춘다.'),
    route('train_schedule', r'(?:KTX|SRT|기차|철도|신칸센|열차)[^\n]{0,24}(?:시간표|몇\s*시|운행|좌석|운임|표\s*값|요금|가격)',
          'letskorail.com · etk.srail.kr · 현지 철도 운영사', '출발·도착역과 날짜를 맞추고 운행 시간표, 운임, 잔여 좌석을 구분한다.'),
    route('subway_arrival', r'지하철[^\n]{0,22}(?:실시간|몇\s*분|도착|몇\s*시\s*와)|\bsubway\s+arrival\b',
          'data.seoul.go.kr/dataList/OA-12764/A/1/datasetView.do · 현지 운영사 도착정보',
          '역·호선·방향과 수신시각을 맞춘다. 정적 시간표만 확보하면 실시간 도착으로 표시하지 않는다.'),
    route('subway_last', r'(?:지하철|\d+호선|(?:^|[\s(])(?!(?:번|지|전|구|영|해|무|배|면|검|방|교|내|외)역(?:\s|$))[가-힣0-9]+역)[^\n]{0,18}(?:막차|첫차)|지하철\s*시간표',
          'seoulmetro.co.kr · 현지 운영사 역별 시간표', '역·방향·평일/휴일·막차 행선지와 환승 가능 여부를 확인한다.'),
    route('bus_arrival', r'(?:시내버스|버스)[^\n]{0,18}(?:실시간|몇\s*분|도착)|버스\s*배차',
          'tago.go.kr · topis.seoul.go.kr · 지자체 BIS', '정류장 ID·노선·방향에 맞는 실시간 예측과 갱신시각을 확인한다.'),
    route('intercity_bus', r'(?:고속|시외)\s*버스|버스\s*터미널[^\n]{0,12}(?:시간표|운임)',
          'kobus.co.kr · txbuse.t-money.co.kr · TAGO', '터미널·운행일·등급·편도 운임을 맞추고 잔여석은 운영사에서 확인한다.'),
    route('transit_disruption', r'(?:지하철|버스|철도|전철|철도\s*노조)[^\n]{0,18}(?:파업|무정차|운행\s*중단|지연|운행\s*재개)',
          '현지 교통 운영사 공지 · 서울 TOPIS', '영향 구간·방향·적용시각을 확인하고 보도시각과 실제 통제상태를 구분한다.'),
    route('road_traffic', r'도로\s*(?:교통|정체|통제)|고속도로[^\n]{0,14}(?:정체|교통|통제)|교통\s*상황',
          'its.go.kr · roadplus.co.kr · 현지 교통당국', '노선·방향·구간·갱신시각을 확인하고 사고와 일반 정체를 구분한다.'),
    route('parking', r'주차장|주차\s*(?:요금|가능|자리)|\bparking\s+(?:fees?|availability)\b',
          '시설 운영사 주차 안내 · 지자체 주차정보', '할인 전후 요금·운영시간·높이와 실시간 잔여면을 구분한다.'),
    route('journey', r'교통편|대중교통\s*(?:경로|환승)|에서.{1,25}(?:까지.{0,10}(?:어떻게\s*(?:가|이동|환승|타)|교통|환승|가는\s*법)|가는\s*법)|\btransit\s+route\b',
          '현지 교통 운영사 시간표 · 지도 대중교통 경로 · GTFS/GTFS-Realtime',
          '출발지·도착지·날짜·출발/도착 시각을 맞추고 이동·환승·도보와 막차 제약을 나눈다.'),
    route('visa', r'입국\s*(?:조건|규정|서류)|무비자|여행\s*비자|전자여행허가|\bvisa\s+requirements\b',
          '목적지 이민당국·대사관 · 0404.go.kr', '여권 발급국·목적·경유·체류 기간·출발일을 확인하고 시행일을 구분한다.'),
    route('game_update', r'게임\s*(?:패치|점검)|서버\s*점검\s*(?:시간|일정)|\bgame\s+patch\b',
          '게임 운영사 공지 · 플랫폼별 패치 노트', '서버/지역·플랫폼·점검과 실제 적용 시각을 확인한다.'),
    route('lol_stove', r'스토브\s*리그(?:\s*(?:결과|현황))?|이적|영입|재계약|계약\s*종료|FA\b|팀\s*떠|(?:재계약|계약)\s*했', LOL_GCD,
          '리그와 다음 시즌을 맞추고, 리그 전체를 묻는다면 첫 검색에 날짜가 표시된 최신 구단 공식 발표 모음을 포함한다. '
          '등록 여부나 전체 로스터가 필요할 때 Riot GCD도 확인한다. 여러 선수가 함께 언급된 이적 보도는 선수별로 '
          '최신 공식 발표와 대조한다. 결과를 묻는다면 발표된 영입·이탈·재계약을 먼저 정리한다. 보도만 확인한 이동은 '
          '보도 단계로 표시하고, 루머와 미발표 자리는 확정 로스터에 넣지 않는다. 자료 기준일과 확인 범위를 남긴다.', scope=LOL),
    route('lol_roster', r'로스터|선수\s*명단|라인업|선발\s*멤버|\brosters?\b', LOL_GCD,
          '등록 선수, 특정 경기 선발과 교체, 1군과 아카데미를 구분하고 스플릿·갱신 날짜를 확인한다.', scope=LOL),
    route(LOL_ASSESSMENT, r'욕받이|전범(?!위)|억울한\s*누명|패배\s*책임|워스트\s*(?:선수|플레이어)',
          LOL_MATCHES + ' · 신뢰할 수 있는 경기 리뷰',
          '요청한 대회·시즌·경기를 맞춘다. 결정적인 플레이에 대한 평가와 과하게 비난받은 경우를 구분하고 각각 구체적인 경기 근거를 짧게 붙인다. '
          '팬덤 전체의 합의나 개인의 단독 책임을 근거 없이 단정하지 않는다.', scope=LOL),
    route('lol_results', RESULT, LOL_MATCHES,
          'LoL e스포츠의 리그·시즌·스플릿·단계와 양 팀을 확인하고 시리즈 스코어, 개별 세트, 진행 상태를 나눈다.', scope=LOL),
    route('lol_standings', STANDINGS, 'legacy.lolesports.com의 Events & Standings · 리그 공식 순위표',
          '대상 리그·스플릿·조와 경기 승패/세트 득실을 확인한다. 글로벌 파워랭킹과 리그 순위는 별개다.', scope=LOL),
    route('lol_schedule', SCHEDULE, LOL_MATCHES,
          'LCK·LPL·LEC 등 명시 리그나 월즈·MSI의 시즌, 스플릿과 단계가 맞는 경기만 골라 한국 시각, 상대, 연기 여부를 확인한다.', scope=LOL),
    route('nba_injury', INJURY, 'official.nba.com의 해당 시즌 NBA Injury Report · 구단 공지',
          '경기와 발표시각이 같은 최신 보고서에서 Out·Doubtful·Questionable·Probable을 각각 구분한다. 출전 확정은 로스터나 경기 기록으로 확인한다.', scope=NBA),
    route('nba_roster', ROSTER, 'nba.com/players/transactions · nba.com/players · 구단',
          '팀·시즌·공식 거래일을 확인한다. 협상 보도, 거래 완료, 활성 로스터와 해당 경기 선발을 구분한다.', scope=NBA),
    route('nba_stats', STATS, 'nba.com/stats · 요청 경기 공식 박스스코어',
          '선수/팀·경기/시즌·정규/플레이오프와 합계/경기당 기준을 맞추고 수치와 표본을 확인한다.', scope=NBA),
    route('nba_results', RESULT, NBA_MATCHES,
          '정규·플레이오프·컵 대회를 확인한다. 한국 날짜와 NBA 경기일, 홈/원정, 진행·종료·연장을 구분한다.', scope=NBA),
    route('nba_standings', STANDINGS, 'nba.com/standings',
          '동·서부, 디비전, 컵 조별 순위 및 정규 시즌을 구분하고 승패·동률 기준을 확인한다.', scope=NBA),
    route('nba_schedule', SCHEDULE, NBA_MATCHES,
          '한국 날짜를 기준으로 홈/원정·팁오프 시각을 확인한다. NBA의 미국 현지 날짜가 전날일 수 있다.', scope=NBA),
    route('mlb_starters', r'선발\s*(?:투수|라인업)|라인업|\bprobable\s+pitchers?\b', 'mlb.com/probable-pitchers · mlb.com/starting-lineups',
          '대진·홈/원정과 더블헤더 경기 번호를 맞추고, 예정 선발과 확정 라인업을 구분한다.', scope=MLB),
    route('mlb_injury', INJURY, 'mlb.com/injury-report · mlb.com/transactions · 구단',
          'IL 등재·등재 효력일·복귀 예상과 복귀 확정을 구분한다.', scope=MLB),
    route('mlb_roster', ROSTER, 'mlb.com/transactions · 구단 공식 로스터',
          '계약·트레이드·옵션·콜업의 공식 거래일, 26인·40인·마이너 로스터와 이적설을 구분한다.', scope=MLB),
    route('mlb_stats', STATS + r'|타율|홈런|방어율|평균자책|타점', 'mlb.com/stats · baseballsavant.mlb.com · MLB 공식 Gameday',
          '시즌·리그·경기 범위와 정규/포스트시즌을 맞춘다. 타율·ERA 등 비율 지표와 표본을 확인한다.', scope=MLB),
    route('mlb_results', RESULT, MLB_MATCHES,
          '한국 날짜와 MLB 공식 경기일을 구분한다. 홈/원정·더블헤더·연기·중단·종료 상태를 대조한다.', scope=MLB),
    route('mlb_standings', STANDINGS, 'mlb.com/standings',
          'AL/NL와 디비전 및 와일드카드, 시즌·기준일을 맞추고 승패와 게임차를 확인한다.', scope=MLB),
    route('mlb_schedule', SCHEDULE, MLB_MATCHES,
          '한국 날짜와 MLB 공식 경기일이 다를 수 있다. 날짜별 시작 시각, 연기·취소·더블헤더를 확인한다.', scope=MLB),
    route('sports_offseason', r'스토브\s*리그', '요청 리그의 등록 자료 · 구단 공식 발표 · 원보도',
          '관련 대화와 구단·선수·리그에서 종목과 시즌을 정한다. 발표·등록·보도·미확인 주장 상태를 구분한다. 종목이 불명확하면 어느 리그인지 확인한다.'),
    route('headlines', r'(?:최신|오늘|최근|주요|주간)\s*(?:헤드라인|뉴스\s*제목|뉴스\s*목록)|\b(?:latest|today.s)\s+headlines\b',
          'Google News RSS · 원언론사', '제목과 RSS 표기 시각을 전달한다. 내용·사건 시각을 해석할 땐 원문을 확인한다.'),
    route('breaking_news', r'속보|방금\s*(?:뉴스|터진\s*일)|\bbreaking\s+news\b',
          '관할 기관 원문 · 통신사 · 독립 취재 원문', '발생·최초 보도·갱신 시각을 구분하고 확인된 사실과 잠정 정보를 나눈다.'),
    route('news_roundup', r'(?:오늘|최근|이번\s*주|최신)\s*(?:뉴스|기사)|뉴스\s*(?:요약|브리핑)|\bnews\s+roundup\b',
          '원언론사 기사 · 관련 기관 공지', '같은 통신사 기사 재전재를 묶고 확인한 기간과 핵심 변화만 정리한다.'),
    route('fact_check', r'팩트\s*체크|사실\s*확인|사실이야|진짜야|\bfact[ -]?check\b',
          '주장의 원자료 · 날짜가 있는 독립 검증', '검증할 주장을 분리하고 원문, 날짜, 반대 증거를 대조한다. 검색 결과가 없으면 미확인으로 둔다.'),
    route('rumor', r'루머|찌라시|소문이\s*사실|\brumou?r\b',
          '당사자 발표 · 공시 · 독립 취재', '확인·부인·미확인 상태를 구분한다. 전파 경로를 묻거나 출처가 충돌하면 최초 출처를 확인한다.'),
    route('announcement', r'공식\s*(?:발표|입장|성명)|보도\s*자료|\bpress\s+release\b',
          '당사자 뉴스룸 · 관할 기관 원문', '발표 주체·게시일·유효일과 정정 여부를 확인한다.'),
    route('interview_summary', r'(?:인터뷰|발언|기자회견|연설|해명)[^\n]{0,24}(?:요약|정리|내용|전문|뭐라|무슨)|패배\s*선언',
          '원방송사·통신사 원문 · 최근 7일 배경 보도 · 필요시 X(cpa_x_search)',
          '밈·별명·축약어가 섞여 있으면 먼저 해당 인물·사건의 최근 7일 배경 맥락을 확인한다. 원인터뷰의 핵심 발언과 기존 입장 대비 변화, 커뮤니티 반응의 실제 대비 지점을 구분한다.'),
    route('social_trend', r'(?:트위터|엑스|X에서|레딧)[^\n]{0,20}(?:반응|트렌드|화제|유행)|\btrending\s+on\s+X\b',
          'cpa_x_search · Reddit 원글 · 원 발표', '원글·인용·재전파와 표본 범위를 구분하고 게시 시각을 대조한다.'),
    route('food_recall', r'식품\s*(?:안전|회수|리콜)|식중독\s*발표|\bfood\s+recall\b',
          'foodsafetykorea.go.kr · 제조사 원 공고', '제품·로트·유통기한·회수 범위와 정정 여부를 확인한다.'),
    route('product_recall', r'리콜|회수\s*(?:대상|공고)|\bproduct\s+recall\b',
          'safetykorea.kr · recall.go.kr · 제조사 공지', '모델번호·제조 기간·판매국과 공고/정정일을 확인한다. 미발견을 안전 판정으로 쓰지 않는다.'),
    route('product_spec', r'(?:제품|모델|스마트폰|노트북|갤럭시|아이폰|맥북|CPU|GPU)[^\n]{0,26}(?:스펙|사양|제원)|스펙\s*(?:비교|알려)|\bproduct\s+specs\b',
          '제조사 모델별 사양 페이지 · 지원 문서', '정확한 모델번호·세대·지역판과 최대값의 조건을 확인한다.'),
    route('product_compare', r'제품\s*비교|(?:아이폰|갤럭시|맥북|이어폰|모니터|노트북|그래픽카드|공유기).{0,35}(?:\bvs\b|비교|차이)|\bcompare\s+(?:the\s+)?(?:phones|products)\b',
          '제조사 사양 · 동일 조건 독립 실측', '세대·옵션·용도별 차이를 같은 조건으로 비교하고 측정값과 광고값을 구분한다.'),
    route('product_recommendation', r'(?:노트북|모니터|(?:스마트|휴대|핸드)폰|(?<![가-힣])폰(?![가-힣])|이어폰|카메라|청소기|공유기|제품|가전)[^\n]{0,15}추천|\bproduct\s+recommendations?\b',
          '제조사 모델 비교 · 독립 실측 · 현지 판매처', '예산·용도·지역·필수 조건에 맞춘 후보를 추리고 실구매가를 확인한다.'),
    route('product_compatibility', r'(?:충전기|케이블|배터리|부품|렌즈|메모리|케이스)[^\n]{0,20}(?:호환|맞아|쓸\s*수)|호환\s*목록|\bcompatible\s+with\b',
          '제조사 호환 목록 · 표준 문서', '양쪽 모델번호와 규격·전력·펌웨어 조건을 맞춘다.'),
    route('product_reviews', r'제품\s*(?:리뷰|후기)|(?:사용|실사용|내돈내산)\s*(?:후기|평가|리뷰|소감)|\bindependent\s+reviews\b',
          '독립 리뷰 원문 · 제조사 사양', '측정 환경·지원 여부·반복적으로 보고된 단점을 확인하고 개인 체험과 실측을 나눈다.'),
    route('ai_model_release',
          r'(?:(?<![a-z0-9])(?:gpt|gemini|claude|deepseek|qwen|kimi|minimax|muse|grok|llama|mistral|glm|zhipu|z\.ai)\b'
          r'|(?:AI|LLM|VLM)\s*모델)[^\n]{0,28}(?:출시|공개|발표|벤치마크|성능|평가|릴리[스즈]|나왔)',
          '공식 블로그·문서 · Hugging Face · OpenRouter/models.dev · X 공식 계정(cpa_x_search)',
          '웹 검색에 48시간 이내 1차 공식 발표가 없고 며칠 전 블로그·SEO 기사만 보이면 색인 지연을 고려해 X(cpa_x_search)나 공식 저장소를 1회 교차 확인한다. 검색 미발견만으로 미출시를 단정하지 않는다. 발표된 변경점과 미공개 항목(벤치마크·가중치·API)을 구분한다.'),
    route('product_launch', r'출시일|출시\s*예정|사전\s*예약|출시(?:됐|되었|했다|한다)|\bproduct\s+launch\b',
          '제조사 뉴스룸 · 국가별 공식 판매처', '공개일·사전예약·출고/판매 개시와 국가를 구분한다.'),
    route('retail_stock', r'재고\s*(?:있|조회|확인)|품절|재입고|\bin\s+stock\b',
          '공식 판매처 · 매장별 상품 페이지', '모델·색상·옵션·배송지·매장의 조회 시각 기준 상태만 말한다.'),
    route('warranty', r'보증\s*(?:기간|정책)|무상\s*수리|AS\s*정책|\bwarranty\s+(?:period|policy)\b',
          '제조사 지역별 보증·지원 페이지', '구매국·모델·구매일·업체 보증과 추가보증 조건을 구분한다.'),
    route('price_history', r'가격\s*(?:추이|변동|이력)|역대\s*최저가|\bprice\s+history\b',
          '다나와 가격 추이 · 동일 지역 판매 기록', '동일 SKU·옵션·판매조건만 비교하고 관측 기간과 누락을 밝힌다.'),
    route('used_price', r'중고\s*(?:가|시세|가격)|당근\s*시세|\bused\s+price\b',
          '공개 거래 완료 기록 · 해당 지역 중고 장터', '판매 희망가와 완료가, 상태·용량·지역·표본 기간을 구분한다.'),
    route('unit_price', r'\d+\s*(?:ml|l|g|kg|개|원)[^\n]{0,35}(?:당\s*(?:가격|얼마)|단가)|단위\s*가격|(?:100\s*(?:ml|g)|1\s*개)당',
          '요청에 적힌 총액·수량', '수량·단위를 정규화하고 같은 기준 단가로 계산한다. 다른 조건은 따로 비교한다.'),
    route('subscription_price', r'(?:구독료|구독\s*가격|요금제\s*(?:비교|가격|얼마)|월정액|\bsubscription\s+price\b)',
          '공급사 지역별 요금표 · 약관', '월/연 결제, 세금, 약정, 갱신가와 첫 달 할인을 구분한다.'),
    route('discount', r'쿠폰|할인\s*(?:코드|행사|받)|특가|\bpromo\s+code\b',
          '판매처 프로모션 공지 · 상품 페이지', '대상·종료일·조건·적립금·카드 할인을 나누고 적용 가능한 실결제액을 확인한다.'),
    route('hotel_price', r'숙박비|호텔\s*(?:요금|가격)|\bhotel\s+rates?\b',
          '호텔 공식 예약 페이지 · 동일 조건 비교 사이트', '체크인/아웃·인원·객실·세금·주차·취소 조건을 맞추고 전체 숙박 금액을 기준으로 비교한다.'),
    route('food_price', r'장바구니\s*물가|(?:계란|우유|쌀|사과|배추|돼지고기)\s*(?:가격|값|시세)|\bgrocery\s+prices\b',
          'kamis.or.kr · price.go.kr · 현지 판매처', '지역·등급·중량·소매/도매 구분과 관측일을 맞춘다.'),
    route('retail_price', r'최저가|실구매가|가격\s*비교|얼마에\s*팔|(?:아이폰|갤럭시|맥북|노트북|모니터|RTX|이어폰|닌텐도|스위치|PS5|제품)[^\n]{0,26}(?:가격|얼마)|^(?:(?:오늘|현재|지금)\s+)?\S{2,32}\s+(?:가격|얼마야|얼마니)(?:\s*(?:알려줘|조회해줘|얼마야))?[?!.]*$|\bretail\s+price\b',
          '제조사 가격 · search.danawa.com · 현지 판매처', '동일 SKU·판매국·통화·세금·배송비·재고를 맞추고 가격 기준시각을 쓴다.'),
    route('ticket_open', r'티켓팅|티켓\s*오픈|예매\s*(?:일정|시작|오픈|언제)|\bticket\s+(?:release|sales)\b',
          '주최측 · 공식 예매처 공지', '선예매와 일반예매, 지역 시각·예매처·대상 제한을 확인한다.'),
    route('concert', r'콘서트|공연\s*(?:일정|시간|라인업)|투어\s*일정|\bconcert\s+dates\b',
          '아티스트·공연장·주최측 · kopis.or.kr', '날짜·도시·공연장·회차와 변경·취소를 확인한다.'),
    route('festival', r'축제\s*(?:일정|언제|추천|뭐|있어)|(?:주말|오늘|지역)\s*축제|\bfestivals?\s+(?:today|schedule)\b',
          '지자체·행사 주최측 · korean.visitkorea.or.kr', '지역·운영일·휴무·우천 변경과 유료 여부를 확인한다.'),
    route('exhibition', r'전시\s*(?:일정|기간|회차|관람)|전시회|\bexhibition\s+dates\b',
          '미술관·박물관·전시장 공식 일정', '전시 기간·휴관·마지막 입장·예약 필요 여부를 확인한다.'),
    route('conference', r'컨퍼런스|콘퍼런스|학회\s*(?:일정|등록)|\bconference\s+(?:schedule|dates)\b',
          '주최측 공식 프로그램 · 등록 페이지', '시간대·세션·온라인/현장·등록 마감 및 변경을 구분한다.'),
    route('cinema_release', r'개봉일|극장\s*개봉|\bmovie\s+release\s+date\b',
          '배급사 · kobis.or.kr · 해당 국가 공식 상영처', '국가별 개봉일·시사회·스트리밍 공개를 구분한다.'),
    route('streaming_schedule', r'방영일|공개\s*회차|(?:몇|\d{1,3})\s*화\s*(?:언제|공개)|OTT\s*공개|\bepisode\s+(?:airs?|release)\b',
          '방송사 · 해당 지역 스트리밍 공식 편성/작품 페이지', '국가·시즌·회차·공개 시각과 편성 변경을 확인한다.'),
    route('sports_result', r'경기\s*결과|(?:경기|최종)\s*스코어|스코어(?!\s*보드)|누가\s*이겼|\b(?:final\s+score|match\s+result)\b',
          '리그 공식 경기센터 · 주최측', '팀·대회·경기 날짜·정규/연장과 경기 종료 여부를 확인한다.'),
    route('sports_schedule', r'경기\s*일정|킥오프|경기\s*언제|\b(?:fixture\s+list|match\s+schedule)\b',
          '리그 공식 경기센터 · 구단 일정', '현지 시각·KST·연기 여부·장소를 확인한다.'),
    route('sports_standings', r'리그\s*순위|승점\s*순위|플레이오프\s*대진|\bleague\s+standings\b',
          '리그 공식 순위표 · 대회 규정', '시즌·라운드·경기수·동률 기준과 갱신일을 확인한다.'),
    route('public_holiday', r'공휴일|대체\s*휴일|대체\s*공휴일|\bpublic\s+holidays?\b',
          'astro.kasi.re.kr · data.go.kr/data/15012690/openapi.do · 현지 정부', '국가·지역·연도별 공식 지정·대체휴일과 개인 근무일을 구분한다.'),
    route('person_death_claim', r'사망\s*(?:설|소식|했|했어)|별세|\bdeath\s+rumou?r\b',
          '유족·소속기관 공식 발표 · 독립 통신사', '동명이인 방지 후 원 발표와 보도 시차를 확인한다. 루머는 확인 전 보류한다.'),
    route('person_role', r'(?:현직|현재|차기|새)\s*(?:CEO|대표이사|회장|대통령|총리|장관)|(?:CEO|대표이사|장관)[^\n]{0,12}(?:누구|교체|임명)|\bcurrent\s+CEO\b',
          '기관 공식 인사·리더십 페이지 · 회사 공시', '임명 발표일·효력일·직무대행 여부를 확인한다.'),
    route('person_transfer', r'이적\s*(?:설|소식|했|오피셜)|선수\s*영입|\btransfer\s+(?:news|rumou?r)\b',
          '구단·리그 공식 등록 · 에이전시', '협상 보도·계약 발표·리그 등록을 구분하고 소속과 날짜를 확인한다.'),
    route('person_appearance', r'(?:출연|인터뷰)\s*(?:일정|했|언제)|공개\s*활동\s*일정|\bpublic\s+appearance\b',
          '방송사·주최측 · 당사자 공개 채널', '공개 행사와 실제 출연 여부·회차를 확인한다. 사적 위치는 조회하지 않는다.'),
    route('person_recent', r'근황|요즘\s*뭐\s*(?:해|하고)|최근\s*행보|\brecent\s+activities\b',
          '공개 당사자·소속기관 프로필 · 원 인터뷰 · 확인된 공개 계정', '공인·공개 활동과 날짜만 확인한다. 동명이인·팬 계정·과거 영상 재게시를 구분하고 사인의 신원을 추적하지 않는다.'),
    route('account_latest', r'(?:계정|트위터|엑스|@[\w]+)[^\n]{0,20}(?:최신\s*글|최근\s*글|새\s*게시물)|\blatest\s+posts?\b',
          'X x_account_timeline · 해당 서비스 공식 공개 프로필', '계정과 날짜를 확인하고 리포스트와 원문을 구분한다.'),
    route('service_status', r'장애\s*(?:현황|공지)|서비스\s*(?:먹통|장애)|(?:GitHub|Discord|Cloudflare)\s*(?:먹통|장애|서비스\s*상태|복구됐)|\bservice\s+(?:status|outage)\b',
          '운영사 상태 페이지 · 인시던트 타임라인', '전체 상태와 특정 구성요소·리전·발생/복구시각을 구분한다.'),
    route('package_version', r'(?:PyPI|npm)\b[^\n]{0,100}(?:최신\s*버전|\blatest\b)',
          'pypi.org/pypi/{name}/json · registry.npmjs.org/{name}/latest', '레지스트리와 이름을 맞추고 npm latest 태그와 시험판을 구분한다.'),
    route('software_release', r'패치\s*노트|릴리[스즈]|최신\s*버전|업데이트\s*(?:날짜|변경|내용|됐)|\b(?:release\s+notes|latest\s+release)\b',
          '공식 릴리스 노트 · GitHub Releases · 공급사 배포 공지', '안정판·시험판·태그·단계 배포의 날짜와 대상 플랫폼을 확인한다.'),
    route('software_support', r'지원\s*종료|서비스\s*종료|\bend.of.life\b|\bEOL\b',
          '공급사 수명주기 정책 · 지원 공지', '버전·제품군·지원 단계·지역별 효력일을 확인한다.'),
    route('compute_sizing',
          r'\b(?:colab|vram|a100|h100|comfyui|int4|fp8)\b|콜랩|콜랍|컴퓨트\s*유닛|양자화|셀프\s*호스팅|로컬\s*구동',
          '공급사 공식 요금표·GPU 사양 · 모델 카드(Hugging Face/GitHub) · 공식 약관/FAQ',
          '공식 요금제의 월 유닛·GPU 종류·실행 제한과 모델 VRAM·양자화 조건을 각각 확인하고, '
          '가능 여부와 월 처리량 산식을 먼저 답한다. 라이선스·이용약관은 확인한 원문 조항만 본론 뒤에 간결히 병기하고 미확인 조항은 단정하지 않는다.'),
    route('protocol_feature',
          r'(?:릴레이|derp|quic|wireguard|websocket|tailscale|테일스케일|netbird|넷버드|vpn|터널)[^\n]{0,24}'
          r'(?:지원|되냐|되지|가능|차이|비교|써|쓰냐)',
          '공식 문서(Docs) · GitHub Releases/Changelog',
          '지목한 특정 기능·프로토콜의 지원 여부뿐 아니라 같은 목적을 해결하는 공식 최신 대안 기능(예: 별도 UDP 릴레이·전송 모드)이 있는지도 함께 확인한다. 문서 추출 실패나 구버전 기억만으로 공식 미지원을 단정하지 않는다.'),
    route('api_reference', r'(?:API|SDK)[^\n]{0,20}(?:공식\s*문서|변경|스펙|지원\s*버전)|\bAPI\s+(?:reference|changelog)\b',
          '공급사 버전별 API 문서 · 공식 변경 이력', 'API 버전·SDK 버전·공식 지원 여부와 폐기 일정을 분리한다.'),
    route('stock_quote', r'주가|주식\s*시세|종목\s*현재가|\bstock\s+price\b',
          '기존 Naver 시세 수집기 · 해당 거래소', '종목코드·통화·관측시각·거래 세션을 맞춘다.'),
    route('market_session', r'증시\s*(?:시황|상황|마감)|(?:국장|미장|코스피|코스닥|나스닥|S&P\s*500)[^\n]{0,15}(?:시황|마감|어때)|프리\s*마켓|애프터\s*마켓',
          '기존 market_brief 수집기 · 해당 거래소 · 원언론사', '시장·세션·거래일을 맞추고 정규장 종가·선물·장외 흐름을 구분한다.'),
    route('earnings', r'실적\s*(?:발표|시즌)|어닝\s*(?:콜|서프라이즈)|\bearnings\s+(?:date|report|call)\b',
          '회사 IR · dart.fss.or.kr · sec.gov/edgar', '회계 기간·발표시각·실적 실제값·컨센서스·가이던스를 구분한다.'),
    route('dividend', r'배당\s*(?:기준일|락|지급일|수익률|금)|\bdividend\s+(?:date|yield)\b',
          '회사 IR · 거래소 · 배당 공시', '배당락·기준일·지급일과 주당 금액·통화·기준 주가를 구분한다.'),
    route('exchange_rate', r'환율|달러\s*원|엔\s*원|\bexchange\s+rate\b',
          '기존 Naver FX · 한국은행 ECOS · 해당 은행 고시', '환율 방향과 1단위/100단위 기준, 시각, 시장 기준과 환전 적용가를 구분한다.'),
    route('crypto_quote', r'(?:비트코인|이더리움|코인|BTC|ETH)\s*(?:가격|시세|현재가)|\bcrypto\s+price\b',
          '기존 Upbit 시세 · 요청한 거래소 · 거래쌍 API', '거래소·통화쌍·관측시각과 거래소 간 가격차를 구분한다.'),
    route('fuel_price', r'휘발유\s*(?:가격|값)|경유\s*(?:가격|값)|주유소\s*(?:가격|최저가)|\bfuel\s+prices?\b',
          '기존 KNOC Opinet 경로 · opinet.co.kr', '유종·지역·리터당 단가·조사 일시와 매장/평균을 구분한다.'),
    route('macro_release', r'소비자물가지수|생산자물가지수|고용\s*지표|기준금리|\b(?:CPI|PPI|FOMC)\b',
          '기존 get_statistics 등록 자료 · 한국은행 · KOSIS · BLS · Fed', '대상국·기준기간·발표와 수정, 계절조정·전월/전년비를 구분한다.'),
    route('air_quality', r'미세\s*먼지|초미세\s*먼지|대기질|\bair\s+quality\b',
          'airkorea.or.kr · 현지 대기질 관측망', 'PM2.5·PM10·AQI 체계, 관측소·관측시각과 예보를 구분한다.'),
    route('weather_warning', r'기상\s*(?:특보|경보|주의보)|(?:호우|대설|폭염|한파|강풍|풍랑)\s*(?:특보|경보|주의보)',
          '기존 weather_hazards · weather.go.kr · 현지 기상청', '지역·발효·해제와 발표 갱신시각을 확인한다.'),
    route('earthquake', r'지진|쓰나미|지진해일|地震|\b(?:earthquake|tsunami)\b',
          '기존 KMA 원보고 · earthquake.usgs.gov · jma.go.jp', '발생시각·위치·규모·기관·정정 여부와 체감 제보를 구분한다.'),
    route('natural_hazard', r'태풍|홍수|침수|산불|산사태|폭우|폭설|\b(?:typhoon|wildfire|landslide)\b',
          '기존 weather_hazards · weather.go.kr · safekorea.go.kr · 관할 기관', '발생·통제·대피·예보 시각을 나누고 공식 확인 전 안전을 단정하지 않는다.'),
    route('weather', r'날씨|일기예보|기상\s*(?:상황|예보|관측)|기온|강수\s*확률|(?:오늘|내일|모레)\s*(?:비|눈)\s*(?:와|오|내려)|\bweather\b|天気',
          '기존 weather_hazards · weather.go.kr · 국외 기상기관', '지역과 기준시점을 맞추고 관측·예보·발표시각을 구분한다.'),
    route('opening_hours', r'영업\s*시간|휴무일|오늘\s*문\s*(?:열|닫)|\bopening\s+hours\b',
          '해당 지점 공식 페이지 · 시설 공지', '지점·요일·휴일·임시휴무·마지막 주문/입장을 확인한다.'),
    route('restaurant', r'맛집\s*(?:추천|어디)|식당\s*(?:추천|메뉴)|점심\s*추천|\brestaurant\s+recommendations?\b',
          '식당 공식 메뉴·안내 · 공개 지도', '지역·예산·메뉴·영업일과 마지막 주문 시간을 확인한다.'),
    route('local_alert', r'재난\s*문자|대피소|단수|정전\s*(?:현황|복구)|\bemergency\s+alert\b',
          'safekorea.go.kr · 지자체·시설 운영사', '구역·발령과 해제시각·영향범위를 확인하고 미확인을 정상으로 해석하지 않는다.'),
    route('policy_change', r'법\s*개정|개정\s*(?:법령|시행일)|규정\s*바뀌|\b(?:law|regulation)\s+change\b',
          'law.go.kr · 관할 기관 공고', '관할·공포·시행·경과규정과 개정안/확정법을 구분한다.'),
    route('public_application', r'지원금|보조금|장학금\s*(?:신청|모집)|\bgrant\s+deadline\b',
          'gov.kr · 실제 시행 기관 공고', '관할·대상 요건·접수기간·필수 서류와 공식 신청 경로를 확인한다.'),
    route('election_result', r'개표\s*(?:현황|결과)|선거\s*(?:결과|당선)|\belection\s+results?\b',
          'info.nec.go.kr · 관할 선거관리기관', '선거구·선거일·개표율·잠정과 공식 확정을 구분한다.'),
    route('world_time', r'지금\s*몇\s*시|현재\s*(?:현지\s*)?시각|\b(?:local\s+time|what\s+time\s+is\s+it\s+in)\b',
          'IANA 시간대 · convert_time', '장소와 시간대를 같은 시점으로 환산하고 서머타임 오프셋을 표시한다.'),
    route('weekday', r'\d{4}[-./]\d{1,2}[-./]\d{1,2}\s*(?:무슨\s*)?요일|(?:어제|오늘|내일|모레)\s*(?:무슨\s*)?요일',
          '표준 그레고리력 · Asia/Seoul', '요청일과 시간대를 기준으로 요일을 계산한다.'),
)

MARKET_IDS = frozenset({'stock_quote', 'market_session', 'earnings', 'dividend',
                        'exchange_rate', 'crypto_quote', 'fuel_price', 'macro_release'})
WEATHER_IDS = frozenset({'weather', 'weather_warning', 'natural_hazard', 'earthquake'})
X_ESCALATION_ROUTES = frozenset({
    'ai_model_release', 'rumor', 'breaking_news', 'fact_check',
    'interview_summary', 'social_trend', 'person_death_claim',
})
ROUTES_BY_ID = {rule.id: rule for rule in ROUTES}
RETRY_REQUEST = re.compile(
    r'^(?:다시|재시도|한\s*번\s*더|다시\s*(?:해\s*봐|해\s*줘|시도(?:해\s*봐|해\s*줘)?|알려\s*줘|찾아\s*봐|해|보여\s*줘))[.!?~]*$', re.I)
FOLLOWUP_VARIATION = re.compile(
    r'^(?:그럼\s*|그러면\s*|대신\s*|혹시\s*)?(?:'
    r'.{1,80}(?:경우는|경우엔|경우에는|라면|이면|바꾸면|줄이면|늘리면|쓰면|사용하는\s*경우|어떨까|로\s*하면|으로\s*하면)'
    r'|.{1,60}(?:대신|로\s*바꿔|으로\s*바꿔))[?？!.]*$')
SKEPTICAL_FOLLOWUP = re.compile(
    r'틀렸|아닌데|아니지\s*않|잘못\s*(?:알|본|됐|된|봤)|'
    r'다시\s*(?:확인|체크|검증|찾아)|'
    r'면세\s*(?:해\s*줌|해\s*줘|돼|되|가능|안\s*돼)|'
    r'할인\s*(?:진짜|정말|아예)\s*없|'
    r'(?:확실(?:해|한가|하니)|(?:진짜|정말)\s*(?:맞아|없어|안\s*돼|되는\s*거))[?？!.\s]*$|'
    r'(?:일반\s*)?(?:루트|경로|노선)(?:에|에서)\s*(?:안\s*(?:들어|지나)|벗어|빠져)', re.I)


def route_by_id(route_id):
    return ROUTES_BY_ID.get(route_id)


def is_retry_request(query):
    return bool(RETRY_REQUEST.fullmatch(normalize(query)))


def is_skeptical_followup(query):
    subject = normalize(query)
    if not subject or len(subject) > 120 or blocks_automatic(query) or PRIVATE.search(subject):
        return False
    return bool(SKEPTICAL_FOLLOWUP.search(subject))


def is_route_followup(query):
    subject = normalize(query)
    if not subject or len(subject) > 100 or blocks_automatic(query) or PRIVATE.search(subject):
        return False
    return bool(RETRY_REQUEST.fullmatch(subject) or FOLLOWUP_VARIATION.fullmatch(subject))

DEFAULT_LOCAL_AREA = '서울 강남구'
LOCAL_AREA_GUIDANCE = (
    '지역 기준은 현재 요청의 지정, 관련 답장·대화의 지역, 기본값 ' + DEFAULT_LOCAL_AREA + ' 순서다. '
    '전국·해외 등 명시 범위와 행사장·역·편명에 묶인 지역을 우선한다. '
    '기본 지역을 적용한 검색과 답변에는 지역명을 표시한다. 정확한 역·주소가 필요한 경우에만 그 정보를 묻는다.'
)
LOCAL_AREA_ROUTES = WEATHER_IDS | frozenset({
    'air_quality', 'airport_transfer', 'bus_arrival', 'subway_arrival', 'subway_last',
    'transit_disruption', 'journey', 'road_traffic', 'parking', 'concert', 'festival',
    'exhibition', 'opening_hours', 'restaurant', 'local_alert', 'food_price', 'fuel_price',
    'used_price', 'retail_price', 'retail_stock', 'hotel_price',
})
NO_SEARCH = re.compile(
    r'(?:주어진|제공한|위의?)\s*(?:숫자|수치|조건|값|자료)(?:으?로)?만(?![가-힣])|'
    r'(?:웹\s*)?(?:검색|조회|조사)(?:은|는|을|를)?\s*(?:하지\s*마|하지\s*말|하지\s*않고|안\s*하고|없이|말고)'
    r'|외부\s*(?:도구|자료)\s*없이|\b(?:no\s+(?:web\s+)?search|without\s+(?:web\s+)?search'
    r'|(?:don.t|do\s+not)\s+(?:browse|search))\b', re.I)
RESEARCH = re.compile(r'팩트\s*체크|사실\s*확인|사실이야|진짜야|출처|검색해|찾아봐|\bfact[ -]?check\b', re.I)
FACT_ONLY = re.compile(r'(?:(?:이거|저거|그거|이게|그게|이\s*말)\s*)?(?:사실이야|진짜야|팩트\s*체크|사실\s*확인|출처|검색해|찾아봐)(?:\s*(?:줘|해줘|좀))?[?!.]*', re.I)
CREATIVE = re.compile(
    r'농담|드립|웃기게|가상\s*(?:시나리오|뉴스)|소설|(?:뉴스|기상)\s*앱\s*(?:개발|만들)'
    r'|코드\s*(?:예제|작성)|(?:문장|표현|단어).{0,12}(?:뜻|의미)|\b(?:fictional|write\s+a\s+story)\b', re.I)
PRIVATE = re.compile(
    r'^(?:나|내|제|저의|우리|너|네|니|야니코|yaniko|다페이위|딥시크쨩)\s+(?:근황|요즘\s*뭐)'
    r'|^요즘\s*뭐\s*(?:해|하고)[?!.]*$', re.I)
REACTION = re.compile(r'코멘트|논평|의견|한마디', re.I)
TRANSLATE = re.compile(r'번역|\btranslat\w*\b', re.I)
ANNOUNCEMENT_MODIFIER = re.compile(r'(?:한|하는|했던|된|되는|할|했다는|됐다는)')
DEEP_RESEARCH = re.compile(
    r'상세(?:히|한|하게)?\s*(?:조사|리서치|검증|분석|비교)'
    r'|자세히|심층|전수|빠짐없이|팀별|구단별|선수별|경기별|세트별|모든|전\s*(?:팀|구단)'
    r'|\b(?:comprehensive|in-depth|exhaustive)\b', re.I)
COMPARISON = re.compile(
    r'비교|순위|랭킹|가성비|최저가|차이|대비|에\s*비해|(?:더|제일|가장)\s*(?:비싸|좋|높|낮|빠르|나은)|(?:더|제일|가장)\s*(?:싸|저렴)|'
    r'\b(?:compare|ranking|cheapest|best value)\b', re.I)
COMPARABLE_FACT = re.compile(
    r'가격|단가|요금|비용|이용료|구독료|성능|처리량|속도|비싸|가성비|최저가|저렴|(?:더|제일|가장)\s*싸|출시|최신\s*버전|벤치마크|지능\s*지수|'
    r'\b(?:price|pricing|cost|benchmark|release|artificial\s+analysis|design\s+arena)\b', re.I)
SOCIAL_RESEARCH = re.compile(
    r'트위터|엑스|레딧|커뮤니티|여론|팬(?:들)?\s*반응|댓글|게시글|'
    r'\b(?:Twitter|Reddit)\b|\bX\s*(?:에서|의|로|도|를|쪽|검색|반응|게시물|글|\.com)', re.I)
MATCH_OTHER_ACTION = re.compile(r'차트|그래프|표로|표\s*(?:정리|작성)|시각화|다이어그램|타임라인|그려|그림|기억해|기억에|이미지|영상')


def normalize(text):
    text = unicodedata.normalize('NFKC', text[:4000])
    text = re.sub(r'```[\s\S]*?(?:```|\Z)|^\s*>[^\n]*', ' ', text, flags=re.M)
    text = re.sub(r'https?://[^\s<>]+|<[@#][!&]?\d+>', ' ', text, flags=re.I)
    return ' '.join(text.replace('`', '').split())


def match_topics(subject):
    matches = []
    scopes = {scope: tuple(scope.finditer(subject)) for scope in SPORT_SCOPES}
    for rule in ROUTES:
        if rule.scope is not None and not scopes[rule.scope]:
            continue
        for match in rule.pattern.finditer(subject):
            if rule.scope is not None:
                distances = {scope: min(max(item.start() - match.end(), match.start() - item.end(), 0)
                                        for item in found)
                             for scope, found in scopes.items() if found}
                if distances[rule.scope] > min(distances.values()):
                    continue
            if all(match.end() <= start or match.start() >= end for _, start, end in matches):
                matches.append((rule, match.start(), match.end()))
                break
    return tuple(rule for rule, _, end in matches
                 if len(matches) == 1 or rule.id != 'announcement'
                 or not ANNOUNCEMENT_MODIFIER.match(subject, end)
                 or any(not ANNOUNCEMENT_MODIFIER.match(subject, other.end())
                        for other in rule.pattern.finditer(subject, end)))


def blocks_automatic(query):
    subject = normalize(query)
    return (NO_SEARCH.search(subject) is not None or TRANSLATE.search(subject) is not None
            or CREATIVE.search(subject) is not None
            or REACTION.search(subject) is not None and RESEARCH.search(subject) is None)


def needs_comparison_evidence(subject):
    """Operational comparisons need same-basis evidence across candidates."""
    return bool(COMPARISON.search(subject) and COMPARABLE_FACT.search(subject))


def classify(query, quoted=''):
    subject = normalize(query)
    if blocks_automatic(query) or PRIVATE.search(subject):
        return ()
    matched = match_topics(subject)
    if quoted and FACT_ONLY.fullmatch(subject):
        topics = match_topics(normalize(quoted))
        matched += tuple(rule for rule in topics if rule not in matched)
    return matched[:2]


def topic_action(query, quoted='', *, suppress_ids=()):
    current = normalize(query)
    if NO_SEARCH.search(current):
        return '외부 검색 없이 주어진 맥락에서 답한다.'
    research = RESEARCH.search(current) and not TRANSLATE.search(current)
    routes = tuple(rule for rule in classify(query, quoted) if rule.id not in suppress_ids)
    response = []
    if research and not routes and not suppress_ids:
        response.append('확인할 주장을 추려 원출처를 찾는다. 답에 필요한 원문과 날짜만 확인한다.')
    if re.search(r'농담|드립|웃기게', current):
        response.append('인용한 말의 맥락에 맞춰 짧은 농담으로 응답한다.')
    elif REACTION.search(current):
        response.append('인용된 사람과 요청자를 구분해 맥락에 어울리는 의견이나 반응을 준다.')
    if routes:
        response.append('대상·기간을 먼저 맞춘다. 요청과 관련 맥락으로 결과를 바꾸는 대상을 정할 수 없을 때만 필요한 조건을 묻는다. '
                        '보충 자료나 검색 결과가 핵심 질문을 뒷받침하면 답하고, 부족한 근거에 필요한 원문만 추가로 확인한다.')
    if any(rule.id in LOCAL_AREA_ROUTES for rule in routes):
        response.append(LOCAL_AREA_GUIDANCE)
    for rule in routes:
        response.append(f'우선 출처·도구는 {rule.sources}. {rule.instruction}')
    return ' '.join(response)
