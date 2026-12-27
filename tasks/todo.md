# GitHub Actions Node 20 경고 수정

## 계획
- [x] 워크플로에서 Node 20 기반으로 경고가 나는 액션 참조 확인
- [x] 공식 릴리스 기준으로 대응할 최신 major 버전 확인
- [x] `.github/workflows/FISIS_monitor.yaml`의 액션 버전 갱신
- [x] 표준 테스트/검증 명령 확인 및 실행
- [x] diff와 비밀정보 포함 여부 점검
- [x] 커밋 및 현재 브랜치로 푸시

## 리뷰
- 표준 테스트 명령은 없음
- 검증: `python3 -m py_compile main.py` 통과
- 검증: Ruby YAML 파싱 통과
- 참고: Python YAML 파싱은 로컬 `PyYAML` 미설치로 실행 불가
- 비밀정보 패턴 검색: 발견 없음

# FISIS 연결 시간 초과 및 오류 주석

## 계획
- [x] 최신 실행과 재실행 기록에서 실제 실패와 테스트 오류 주석 구분
- [x] FISIS 요청 재시도 간격 조정과 테스트 출력 격리
- [x] 재시도, 오류 전파 및 상태 보존 검증
- [ ] 푸시 후 GitHub Actions 실행 확인

## 리뷰
- 실행 `52041103936`의 첫 시도에서 두 분기 모두 FISIS에 연결하지 못했으며, 두 번째 시도는 성공했다.
- `HTTP 503`과 `FISIS err_cd=020` 주석은 단위 테스트가 만든 오류였다.
- Python 3.11 단위 테스트 18개 통과, 워크플로 YAML 파싱 통과.
