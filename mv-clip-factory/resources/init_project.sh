#!/bin/bash
# ============================================================
# MV Clip Factory — 프로젝트 초기화 스크립트
# 사용법: bash init_project.sh <프로젝트명>
# 예시:   bash init_project.sh my-first-mv
#
# 허브 서버 루트 폴더에서 실행하세요.
# 생성된 project.json이 있으면 허브 서버가 자동 인식합니다.
# ============================================================

set -e

if [ -z "$1" ]; then
    echo "사용법: bash init_project.sh <프로젝트명>"
    echo "  예시: bash init_project.sh my-first-mv"
    exit 1
fi

HUB_DIR="$(pwd)"
PROJECT_NAME="$1"
PROJECT_DIR="$HUB_DIR/$PROJECT_NAME"
TODAY=$(date +%Y-%m-%d)

# slug: 소문자 + 하이픈
SLUG=$(echo "$PROJECT_NAME" | tr '[:upper:]' '[:lower:]' | tr ' ' '-')

echo "MV 프로젝트 초기화: $PROJECT_NAME"
echo "  경로: $PROJECT_DIR"
echo ""

if [ -d "$PROJECT_DIR" ]; then
    echo "이미 존재하는 폴더입니다: $PROJECT_DIR"
    exit 1
fi

# 1. 폴더 구조 생성
mkdir -p "$PROJECT_DIR"/{storyboard,references,images,clips,output}

cd "$PROJECT_DIR"

# 2. project.json (허브 서버 자동 인식)
cat > project.json << JSON
{
  "name": "$PROJECT_NAME",
  "slug": "$SLUG",
  "subtitle": "",
  "description": "",
  "color": "#4A90D9",
  "image_dir": "images",
  "clip_dir": "clips",
  "prompts_file": "prompts.json"
}
JSON

# 3. prompts.json (빈 상태 — 스토리보드 완성 후 채움)
cat > prompts.json << 'PROMPTS'
{
}
PROMPTS

# 4. constitution.md (스타일/예산 불변 규칙)
cat > constitution.md << CONST
# Constitution — $PROJECT_NAME

## 프로젝트 목표
[핵심 목표를 1~2문장으로 작성]

## 불변 규칙
1. **스타일 일관성**: [영상 미학/톤]
2. **캐릭터 잠금**: [주요 캐릭터 설명]
3. **컬러 팔레트**: [주요 색상 HEX]
4. **구조 고정**: [씬 수 / 이미지 수 / 클립 수 / 총 길이]
5. **비용 한도**: [예산]

## 기술 스택
- 이미지 생성: Google Imagen 4.0
- 영상 클립: Google Veo 3.0 (폴백: fal.ai Wan2.2)
- 대시보드: hub_server.py (Port 8787)
- 최종 편집: ffmpeg
CONST

# 5. progress.md
cat > progress.md << PROG
# $PROJECT_NAME — Progress

## 현재 상태
- Phase: 0 (초기화 완료)
- 다음 할 일: Phase 1 — 레퍼런스 수집 및 음원 확보

## Phase 체크리스트
- [x] Phase 0: 프로젝트 초기화
- [ ] Phase 1: 레퍼런스 분석 & 음원 확보
- [ ] Phase 2: 가사 작성 & 런닝타임 검증
- [ ] Phase 3: 음원 분석 → 스토리보드 설계
- [ ] Phase 3.5: 1장 도구 비교 테스트
- [ ] Phase 4: 이미지 일괄 생성
- [ ] Phase 5: AI 영상 클립 배치 생성
- [ ] Phase 6: 나레이션/자막 (선택)
- [ ] Phase 7: ffmpeg 편집 & 최종 출력
- [ ] Phase 8: 검수 & 버전 태깅

## 작업 이력
| 날짜 | Phase | 작업 내용 | 상태 |
|------|-------|-----------|------|
| $TODAY | 0 | 프로젝트 초기화 | 완료 |
PROG

# 6. build_mv.sh (최종 편집)
cat > output/build_mv.sh << 'BUILD'
#!/bin/bash
set -e
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CLIP_DIR="$PROJECT_DIR/clips"
OUTPUT_DIR="$PROJECT_DIR/output"
MUSIC="$PROJECT_DIR/music.mp3"

mkdir -p "$OUTPUT_DIR"

CONCAT_LIST="$OUTPUT_DIR/concat_list.txt"
> "$CONCAT_LIST"
for f in $(ls "$CLIP_DIR"/*.mp4 2>/dev/null | sort); do
    echo "file '$f'" >> "$CONCAT_LIST"
done

CLIP_COUNT=$(wc -l < "$CONCAT_LIST" | tr -d ' ')
if [ "$CLIP_COUNT" -eq 0 ]; then
    echo "clips/ 폴더에 .mp4 파일이 없습니다."
    exit 1
fi
echo "$CLIP_COUNT개 클립 발견"

echo "클립 이어붙이기..."
ffmpeg -y -f concat -safe 0 -i "$CONCAT_LIST" \
    -c:v libx264 -preset fast -crf 23 -pix_fmt yuv420p \
    -an "$OUTPUT_DIR/final.mp4"

if [ -f "$MUSIC" ]; then
    echo "음원 합성..."
    VIDEO_DUR=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUTPUT_DIR/final.mp4")
    ffmpeg -y -i "$OUTPUT_DIR/final.mp4" -i "$MUSIC" \
        -c:v copy -c:a aac -b:a 192k \
        -t "$VIDEO_DUR" -shortest \
        "$OUTPUT_DIR/final_with_music.mp4"
    echo "output/final_with_music.mp4 생성"
fi

echo "편집 완료!"
ls -lh "$OUTPUT_DIR"/final*.mp4
BUILD
chmod +x output/build_mv.sh

# 7. .gitignore
cat > .gitignore << 'GIT'
.env
.env.*
__pycache__/
*.pyc
.DS_Store
_temp/
GIT

echo ""
echo "초기화 완료: $PROJECT_NAME"
echo ""
echo "생성된 파일:"
echo "  project.json       — 허브 서버 자동 등록"
echo "  prompts.json       — 이미지→영상 프롬프트 DB"
echo "  constitution.md    — 스타일/예산 불변 규칙"
echo "  progress.md        — Phase 진행 추적"
echo "  output/build_mv.sh — ffmpeg 최종 편집"
echo ""
echo "다음 단계:"
echo "  1. constitution.md 에서 스타일/예산 확정"
echo "  2. 허브 서버 재시작: python3 hub_server.py"
echo "  3. http://localhost:8787 에서 프로젝트 확인"
