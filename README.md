# MV Clip Factory

**AI 뮤직비디오 제작 파이프라인** — Claude Code 커스텀 스킬

레퍼런스 영상 분석 → 가사 작성 → 스토리보드 → 이미지 생성 → AI 영상 클립 생성 → 최종 MV 편집까지,
**8단계 파이프라인**으로 AI 뮤직비디오를 제작합니다.

> 실전 MV 3편 제작 경험(72시간 → 12시간 단축, 비용 $34 → $20 절감)에서 도출된 원칙과 패턴을 담고 있습니다.

---

## 주요 기능

| 기능 | 설명 |
|------|------|
| **8단계 파이프라인** | 프로젝트 초기화 → 레퍼런스 → 가사 → 스토리보드 → 이미지 → 영상 → 편집 → 검수 |
| **멀티 프로젝트 허브** | 여러 MV를 하나의 웹 대시보드(localhost:8787)로 통합 관리 |
| **스토리보드 페이지** | 프로젝트별 이미지 그리드 + 클립 생성 + 실시간 상태 모니터링 |
| **웹 위자드** | YouTube URL → 프레임 추출 → 스타일 변환 → 프로젝트 자동 생성 |
| **캐릭터 일관성** | 타임라인별 character_lock으로 캐릭터 외형 자동 고정 |
| **자동 폴백** | Veo 3.0 → 3.0-fast → 2.0 → fal.ai Wan 2.2 (Rate Limit 자동 대응) |
| **비용 추적** | 실시간 클립 비용 대시보드 + 프로젝트별 예산 관리 |

---

## 설치 방법

### 1. Claude Code 스킬로 설치 (권장)

```bash
# 프로젝트 루트에서 스킬 폴더로 복사
git clone https://github.com/ninestonelee/mv-clip-factory.git
cp -r mv-clip-factory/mv-clip-factory /your/project/.claude/skills/
```

Claude Code에서 `/mv-clip-factory` 슬래시 커맨드로 실행됩니다.

### 2. 허브 서버 독립 실행

스킬 없이 허브 서버만 사용할 수도 있습니다:

```bash
git clone https://github.com/ninestonelee/mv-clip-factory.git
cd mv-clip-factory

# 허브 서버 + 초기화 스크립트를 작업 폴더에 복사
cp mv-clip-factory/resources/hub_server_template.py /your/workspace/hub_server.py
cp mv-clip-factory/resources/init_project.sh /your/workspace/
```

---

## 빠른 시작 (5분)

### Step 1: 의존성 설치

```bash
pip install google-genai Pillow
brew install ffmpeg yt-dlp   # macOS
# apt install ffmpeg yt-dlp  # Linux
```

### Step 2: API 키 설정

```bash
# Google AI Studio에서 발급: https://aistudio.google.com/apikey
export GOOGLE_API_KEY='your-google-api-key'

# (선택) fal.ai 사용 시: https://fal.ai/dashboard/keys
export FAL_KEY='your-fal-key'
```

### Step 3: 허브 서버 실행

```bash
cd /your/workspace
python3 hub_server.py
# → http://localhost:8787 에서 허브 페이지 오픈
```

### Step 4: 첫 프로젝트 만들기

**방법 A: 웹 위자드 (초보자 추천)**
1. http://localhost:8787/new/ 접속
2. YouTube URL 입력 → 자동 다운로드
3. 프레임 추출 → 스타일 변환 → 프로젝트 생성
4. 허브에서 클립 생성 시작

**방법 B: CLI 초기화**
```bash
bash init_project.sh my-first-mv
# → my-first-mv/ 폴더에 project.json, prompts.json, constitution.md 등 생성
# → 허브 서버 재시작하면 자동 인식
```

---

## 사용 팁

### 1. 반드시 음원을 먼저 확보하세요

> 음원의 에너지 프로파일(BPM, 에너지 변화)이 씬 분할의 기준입니다.
> 음원 없이 씬을 나누면 반드시 재조정이 필요합니다.

- Suno AI로 음원 생성 → `music.mp3`로 프로젝트 루트에 저장
- librosa로 에너지 분석 후 씬 경계 결정

### 2. 1장 테스트 → N장 실행

비용을 아끼는 가장 확실한 방법입니다:

```
대표 이미지 1장 생성
    ↓
같은 이미지로 Veo / Wan 2.2 비교 (30분, ~$0.60)
    ↓
최적 도구 결정
    ↓
나머지 전체 배치 생성
```

도구를 잘못 선택하면 N클립을 폐기해야 합니다 (실제 사례: Kling AI 5클립 폐기 = $2.50 + 2시간 낭비).

### 3. character_lock을 꼭 정의하세요

캐릭터가 등장하는 MV에서 가장 중요한 설정입니다:

```json
{
  "character_lock": {
    "주인공": {
      "present": "30대 한국 여성, 검은 단발, ...",
      "flashback": "같은 여성 20대, 긴 머리, ..."
    }
  }
}
```

타임라인별로 분리 정의하면 캐릭터 재생성률이 **50% → 0%**로 줄어듭니다.

### 4. prompts.json을 완성한 뒤 한 번에 생성하세요

```bash
# 1. 프롬프트 목록 확인 (생성하지 않음)
python3 generate_images.py --dry-run

# 2. 전량 일괄 생성
python3 generate_images.py

# 3. 실패분만 재생성
python3 generate_images.py --missing
```

분할 생성(57장 → 9장 → 3장)은 3일에 걸쳐 비효율이 발생합니다.

### 5. Veo Rate Limit에 대비하세요

Veo 3.0은 동시 요청 제한이 엄격합니다:

| 설정 | 권장값 |
|------|--------|
| 동시 요청 | 3~4개 |
| 배치 간격 | 90초 |
| 429 에러 시 | 60~120초 대기 |
| 3회 실패 시 | fal.ai Wan 2.2로 폴백 |

허브 서버가 이 로직을 자동으로 처리합니다.

### 6. ffmpeg `-shortest` 함정에 주의하세요

```bash
# 합성 전 반드시 길이 확인!
ffprobe -v error -show_entries format=duration -of csv=p=0 mv_visual_only.mp4
ffprobe -v error -show_entries format=duration -of csv=p=0 music.mp3

# 영상 > 음원이면 뒤쪽 클립이 잘립니다
```

### 7. 비용 감각을 익히세요

| 규모 | Veo 3.0 기준 | Wan 2.2 기��� |
|------|-------------|-------------|
| 숏폼 (5클립) | ~$2.50 | ~$0.50 |
| 미니 MV (20클립) | ~$10 | ~$2 |
| 풀 MV (60클립+) | ~$30+ | ~$6+ |
| 이미지 (Imagen 4.0) | $0.04/장 | - |

---

## 기술 스택

| 용도 | 도구 | 비용 |
|------|------|------|
| 이미지 생성 | Google Imagen 4.0 / FLUX.2 Pro | $0.04~0.10/장 |
| 영상 생성 | Google Veo 3.0 / fal.ai Wan 2.2 | $0.10~0.50/클립 |
| 음악 생성 | Suno AI | 무료~$10/곡 |
| 나레이션 | Edge TTS (한국어) | 무료 |
| 편집 | ffmpeg | 무료 |
| 대시보드 | Python HTTP Server | 무료 |

---

## 파일 구조

```
mv-clip-factory/
├── README.md                             # 이 파일
└── mv-clip-factory/
    ├── SKILL.md                          # 전체 워크플로우 문서 (1200줄+)
    └── resources/
        ├── hub_server_template.py        # 멀티 프로젝트 허브 서버
        ├── server_template.py            # 단일 프로젝트 서버 (레거시)
        ├── init_project.sh               # 프로젝트 초기화 스크립트
        ├── project_template.json         # project.json 템플릿
        └── prompts_template.json         # 프롬프트 DB 템플릿
```

---

## 허브 서버 스크린샷

허브 서버 실행 시 볼 수 있는 화면:

- **허브 홈** (`/`) — 전체 프로젝트 카드 + 진행률 + 비용 통계
- **프로젝트 상세** (`/{slug}/`) — 이미지 그리드 + 클립 생성 + 실시간 상태
- **새 MV 위자드** (`/new`) — YouTube URL → 5단계 자동 프로젝트 생성

---

## FAQ

**Q: Google API Key는 어디서 발급하나요?**
A: [Google AI Studio](https://aistudio.google.com/apikey)에서 무료로 발급됩니다. Imagen 4.0과 Veo 3.0 모두 같은 키로 사용합니다.

**Q: fal.ai는 꼭 필요한가요?**
A: 아닙니다. Veo 3.0만으로 제작 가능합니다. fal.ai는 Rate Limit 폴백이나 저비용 대안으로 사용합니다.

**Q: 음원 없이도 MV를 만들 수 있나요?**
A: 가능하지만 권장하지 않습니다. 음원의 에너지 프로파일이 씬 분할의 기준이므로, 음원을 먼저 확보하는 것이 효율적입니다.

**Q: Windows에서도 동작하나요?**
A: 허브 서버(Python)와 ffmpeg는 Windows에서도 동작합니다. `init_project.sh`는 bash 스크립트이므로 Git Bash나 WSL에서 실행하세요.

**Q: Claude Code 없이 사용할 수 있나요?**
A: 네. `hub_server.py`와 `init_project.sh`만으로 프로젝트 관리 + 클립 생성이 가능합니다. SKILL.md는 워크플로우 가이드로 참고하세요.

---

## 라이선스

MIT License

---

## 기여

이슈나 PR을 환영합니다. 실전 MV 제작 경험에서 발견한 교훈이 있다면 공유해주세요.
