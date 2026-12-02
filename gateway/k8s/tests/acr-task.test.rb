# Render the same Go template used by ACR and check the effective Docker command.
require 'open3'
require 'shellwords'
require 'tempfile'
require 'yaml'

task = File.read(File.join(__dir__, '..', 'build-app.yaml'))
Tempfile.create('gateway-acr-task') do |file|
  file.write(task.gsub('.Values', '.data'))
  file.flush
  [false, true].repeated_permutation(2) do |latest, refresh|
    image = 'registry.example/app/publish-task-gateway-web-api:v1'
    revision = 'a' * 40
    tags = [image]
    inputs = ["--from-literal=image=#{image}", "--from-literal=revision=#{revision}"]
    if latest
      tags << 'registry.example/app/publish-task-gateway-web-api:latest'
      inputs << "--from-literal=latestImage=#{tags.last}"
    end
    inputs << '--from-literal=refresh=force' if refresh
    yaml, error, status = Open3.capture3('kubectl', '--kubeconfig=/dev/null', 'create',
      'configmap', 'fixture', '--dry-run=client', "-o=go-template-file=#{file.path}", *inputs)
    raise error unless status.success?
    steps = YAML.safe_load(yaml).fetch('steps')
    raise 'expected one build and one push' unless steps.size == 2
    build, push = steps
    expected = ['-f', 'k8s/Dockerfile', '--build-arg', "SOURCE_REVISION=#{revision}"]
    expected.concat(['--no-cache', '--pull']) if refresh
    tags.each { |tag| expected.concat(['-t', tag]) }
    raise 'unexpected build command' unless Shellwords.split(build.fetch('build')) == expected + ['.']
    raise 'BuildKit must be enabled' unless build.fetch('env').include?('DOCKER_BUILDKIT=1')
    raise 'unexpected push targets' unless push.fetch('push') == tags
    puts "ACR task passed (latest=#{latest}, refresh=#{refresh})"
  end
end
