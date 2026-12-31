# 게임레이더 (Android / Capacitor)

PC 없이 **GitHub Actions**만으로 `app-debug.apk` 및 `app-release.aab`를 빌드하는 프로젝트입니다.

## 빠른 시작 (3단계)
1. GitHub에 **공개(Public)** 저장소 생성 후 이 폴더 파일 전체 업로드
2. `www/deals.js` 2번째 줄의 `USER/REPO`를 본인 GitHub 아이디/저장소 이름으로 변경
3. GitHub 상단 **Actions → Android Build → Run workflow** 클릭 → 끝난 뒤 `debug-apk` 내려받아 안드로이드 폰에 설치!

## 서명 키 (Play 스토어 출시용, 최초 1회)
- GitHub Secrets에 `KEYSTORE_BASE64`, `KEYSTORE_PASSWORD` 등록 시 `release-aab`가 자동 생성됩니다.
