SESSION_ID=test-session
APIKEY=local-dev-key

curl -X POST "http://127.0.0.1:3000/v1/sessions/${SESSION_ID}/messages" \
  -H "Authorization: Bearer ${APIKEY}" \
  -H "Content-Type: application/json" \
  -d '{
    "content": "帮我生成10条模拟数据，在当前目录生成，同时复制一份到上一层",
    "stream": true
  }'

curl -X DELETE "http://127.0.0.1:3000/v1/sessions/${SESSION_ID}" \
  -H "Authorization: Bearer ${APIKEY}"
