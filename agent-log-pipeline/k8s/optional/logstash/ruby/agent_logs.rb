# Logstash ruby filter：與 ingest-api 對齊的處理邏輯。
#
#   1. X-Agent-Token: <token> → agent（AGENT_TOKENS，格式與 ingest-api 相同）
#      ⚠️ Logstash 的 http input 會把 Authorization header 丟掉，pipeline 拿不到，
#         所以走 Logstash 的團隊要改用 X-Agent-Token header（token 值相同）。
#      token 錯誤：丟掉事件（http input 已經回 200，呼叫端不會知道 —— Logstash 的限制）
#   2. index = log-{agent}；agent.name 以 token 為準
#   3. ref 檢查白名單（ARTIFACT_URL_ALLOWLIST，語法與 common/allowlist.py 相同）
#   4. 每個允許的 URL 產生一筆 artifact-registry 事件（_id = sha256(url)，status=pending）
#
# ⚠️ 白名單邏輯是 Python 版的 Ruby 翻寫；修改其中一邊時請同步修改另一邊。
require 'json'
require 'digest'
require 'uri'
require 'time'

DEFAULT_PORTS = { 'http' => 80, 'https' => 443 }.freeze
# http input / json codec（ECS v8）自動加上的欄位：不是 agent 送來的內容，寫入前移除。
# event.original 是整份 body 的副本，不移除會讓儲存量翻倍。
INPUT_FIELDS = %w[http url user_agent host @version [event][original]].freeze

def register(params)
  @ref_field = params.fetch('ref_field', 'ref')
  @index_prefix = params.fetch('index_prefix', 'log-')
  @registry_index = params.fetch('registry_index', 'artifact-registry')

  @token_to_agent = {}
  JSON.parse(ENV.fetch('AGENT_TOKENS', '{}')).each do |agent, tokens|
    unless agent =~ /\A[a-z0-9][a-z0-9_.]{0,62}\z/
      raise ArgumentError, "invalid agent name #{agent.inspect}: use [a-z0-9_.]"
    end
    Array(tokens).each { |t| @token_to_agent[t] = agent }
  end
  @rules = parse_allowlist(ENV.fetch('ARTIFACT_URL_ALLOWLIST', ''))
end

def filter(event)
  headers = event.get('[@metadata][input][http][request][headers]') || {}
  agent = lookup_agent(headers['x_agent_token'].to_s.strip)
  return [] if agent.nil?

  INPUT_FIELDS.each { |f| event.remove(f) }
  event.remove('event') if event.get('event').is_a?(Hash) && event.get('event').empty?
  index = "#{@index_prefix}#{agent}"
  existing_agent = event.get('agent')
  event.set('agent', (existing_agent.is_a?(Hash) ? existing_agent : {}).merge('name' => agent))
  event.set('[@metadata][kind]', 'log')
  event.set('[@metadata][index]', index)

  ids = []
  rejected = []
  registry = []
  now = Time.now.utc.iso8601(3)
  extract_refs(event.get(@ref_field)).each do |url|
    if allowed?(url)
      aid = Digest::SHA256.hexdigest(url)
      next if ids.include?(aid)
      ids << aid
      registry << registry_event(aid, url, agent, index, now)
    else
      rejected << url
    end
  end
  event.set('artifact_ids', ids) unless ids.empty?
  event.set('artifact_rejected_refs', rejected) unless rejected.empty?

  registry + [event]
end

# ---------------------------------------------------------------- helpers

def lookup_agent(token)
  return nil if token.empty?
  found = nil
  # 逐一比對，不用 hash 查詢，避免時序差異
  @token_to_agent.each { |known, agent| found = agent if secure_compare(known, token) }
  found
end

def secure_compare(a, b)
  return false unless a.bytesize == b.bytesize
  r = 0
  a.bytes.zip(b.bytes) { |x, y| r |= x ^ y }
  r.zero?
end

def extract_refs(value)
  candidates = value.is_a?(Array) ? value.select { |v| v.is_a?(String) } : (value.is_a?(String) ? [value] : [])
  candidates.map(&:strip).reject(&:empty?)
end

def registry_event(aid, url, agent, index, now)
  e = LogStash::Event.new(
    'artifact_id' => aid, 'url' => url, 'url_host' => URI.parse(url).host.downcase,
    'agent' => agent, 'source_index' => index, 'status' => 'pending', 'attempts' => 0,
    'first_seen_at' => now, 'updated_at' => now, 'next_attempt_at' => now
  )
  e.set('[@metadata][kind]', 'registry')
  e.set('[@metadata][index]', @registry_index)
  e.set('[@metadata][artifact_id]', aid)
  e
end

def normalize_path(raw)
  segments = []
  URI::DEFAULT_PARSER.unescape(raw.to_s).split('/').each do |s|
    next if s.empty? || s == '.'
    s == '..' ? segments.pop : segments << s
  end
  '/' + segments.join('/')
end

def parse_allowlist(raw)
  raw.split(/[,\n]/).map(&:strip).reject(&:empty?).map do |entry|
    if entry.include?('://')
      u = URI.parse(entry)
      raise ArgumentError, "invalid allowlist entry: #{entry}" unless DEFAULT_PORTS.key?(u.scheme.to_s.downcase) && u.host
      prefix = normalize_path(u.path)
      prefix += '/' if u.path.end_with?('/') && prefix != '/'
      { host: u.host.downcase, port: u.port, scheme: u.scheme.downcase, prefix: prefix }
    else
      host, port = entry.split(':', 2)
      raise ArgumentError, "invalid allowlist entry: #{entry}" if host.to_s.empty? || host.include?('/')
      { host: host.downcase, port: port && Integer(port), scheme: nil, prefix: nil }
    end
  end
end

def host_match?(pattern, host)
  return host == pattern unless pattern.start_with?('*.')
  suffix = pattern[1..]
  host.end_with?(suffix) && host.length > suffix.length
end

def allowed?(url)
  u = URI.parse(url)
  scheme = u.scheme.to_s.downcase
  return false unless DEFAULT_PORTS.key?(scheme) && u.host && u.userinfo.nil?
  host = u.host.downcase
  port = u.port || DEFAULT_PORTS[scheme]
  path = normalize_path(u.path)
  @rules.any? do |r|
    next false unless host_match?(r[:host], host)
    next false if r[:port] && r[:port] != port
    next false if r[:scheme] && r[:scheme] != scheme
    next true unless r[:prefix]
    pre = r[:prefix]
    pre.end_with?('/') ? (path.start_with?(pre) || "#{path}/" == pre) : (path == pre || path.start_with?("#{pre}/"))
  end
rescue URI::Error, ArgumentError
  false
end
