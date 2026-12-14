import boto3
import os
import yaml
import jinja2
import json
import tempfile
import base64
import re
import sys
from contextlib import contextmanager
from botocore.exceptions import ClientError, NoCredentialsError
from subprocess import run, check_output, CalledProcessError
from time import sleep

# EKS cluster name per generation. A refactor that renames clusters adds a
# generation here; stacks then move to it in STACK_CLUSTER_GENERATION, and
# single apps can move ahead of their stack with target_eks_cluster.
#   gen1: the original clusters
#   gen2: clusters built by ansible-role-adexk8s
CLUSTER_NAME_FORMATS={
    "gen1":"adexk8s-eks-cluster-{stack}",
    "gen2":"adexk8s-{stack}-eks-cluster",
}
# Generation each stack deploys to unless the app's k8s vars set target_eks_cluster
STACK_CLUSTER_GENERATION={
    "sand":"gen1",
    "dev":"gen1",
    "test":"gen2",
    "stage":"gen1",
    "prod":"gen1",
}

def resolve_cluster_name(stack,var_data=None):
    """
        target_eks_cluster in the app's k8s vars picks a generation (gen1,
        gen2, ...) or names a cluster outright; without it the stack's
        default generation applies.
    """
    target=str((var_data or {}).get('target_eks_cluster') or STACK_CLUSTER_GENERATION.get(stack) or '')
    generations=", ".join(CLUSTER_NAME_FORMATS)
    if not target:
        raise ValueError(f"Stack '{stack}' has no default cluster generation; set target_eks_cluster to one of {generations} or a cluster name")
    if target in CLUSTER_NAME_FORMATS:
        return CLUSTER_NAME_FORMATS[target].format(stack=stack)
    if re.fullmatch(r"gen\d+",target):
        raise ValueError(f"target_eks_cluster: unknown cluster generation '{target}' (known: {generations})")
    return target

def read_cluster_vars(filename):
    """
        The k8s vars for cluster selection only. A missing file means the
        stack default, as before target_eks_cluster existed.
    """
    if not filename or not os.path.exists(filename):
        print(f"k8sdeploy: {filename} not found; using the stack's default cluster generation", file=sys.stderr)
        return {}
    with open(filename, 'r') as f1:
        return yaml.safe_load(f1.read()) or {}

class KubernetesDeploy():
    def __init__(self,var_filename,stack,ecr_account_id):
        self.stack=stack
        self.default_path=f"{os.path.dirname(os.path.abspath(__file__))}"
        self.account=""
        self.vars=self.__deploy_data__(var_filename,ecr_account_id)
        self.rollout_restart=False
        self.eks=boto3.client('eks')
        self.cluster_name=resolve_cluster_name(self.stack,self.vars)

    def __deploy_data__(self,filename,ecr_account_id):
        self.checkAWSToken(ecr_account_id)
        var_data=self.read_variable_file(filename)
        # manual inputs
        var_data['ecr_account_id'] = ecr_account_id
        var_data['target_stack']=self.stack
        var_data['target_image_tag']=self.get_target_image_tag(var_data,self.stack)
        # secrets and config map vars
        secret_cm=self.generate_secret_configmap_data(var_data)
        data = secret_cm | var_data 
        data=self.get_cert_arn(data)
        data=self.get_tag_data(data)
        data = self.load_defaults('default_vars.yml',data) | data
        data = self.set_ingress_tag_data(data)
        data = self.set_hpa_data(data)
        d=data.pop("target_app_secrets_ref",None)
        d=data.pop("target_app_env",None)
        d=data.pop("ingress_additional_tags",None)
        return data
    
    def get_target_image_tag(self,val,target_stack):
        """
            get target_image_tag 
        """
        if "target_app_env" in val.keys():
            for itm in val["target_app_env"]:
                if itm['name'] == "VERSION":
                    return itm['value']
        if val.get('target_image_tag', ''):
            return val['target_image_tag']
        else:
            return target_stack
            
    def load_defaults(self,filename,data):
        path=f"{self.default_path}/default_vars"
        templateLoader = jinja2.FileSystemLoader(searchpath=path)
        template_env=jinja2.Environment(loader=templateLoader, autoescape=True)
        template=template_env.get_template(filename)
        return yaml.safe_load(template.render(**data))

    def set_ingress_tag_data(self,var_data):
        if var_data['ingress_additional_tags']:
            # Default tags
            default_tags=self.parse_tags(var_data['ingress_tags'],'ingress_tags')
            # Additional tags
            additonal_tags=self.parse_tags(var_data['ingress_additional_tags'],'ingress_additional_tags')
            # Merge tags
            tags=default_tags | additonal_tags
            tags_string=",".join([f"{key}={value}" for key, value in tags.items()])
            var_data['ingress_tags']=tags_string
        return var_data
    
    def set_hpa_data(self,var_data):
        """
            Resolve and check the HPA settings when target_hpa_enabled, so a bad
            config fails before anything is applied rather than as an HPA that
            shows <unknown> targets and never scales.
        """
        if not var_data.get('target_hpa_enabled'):
            return var_data
        def is_set(value):
            return value is not None and value != ''
        if not is_set(var_data.get('target_hpa_min_replicas')):
            var_data['target_hpa_min_replicas']=var_data['target_replica_count']
        if not is_set(var_data.get('target_hpa_max_replicas')):
            raise ValueError("target_hpa_max_replicas is required when target_hpa_enabled is True")
        min_replicas=int(var_data['target_hpa_min_replicas'])
        max_replicas=int(var_data['target_hpa_max_replicas'])
        if min_replicas < 1 or max_replicas < min_replicas:
            raise ValueError(f"HPA needs 1 <= target_hpa_min_replicas ({min_replicas}) <= target_hpa_max_replicas ({max_replicas})")
        utilization=[name for name in ('target_hpa_cpu_utilization','target_hpa_memory_utilization') if is_set(var_data.get(name))]
        if not utilization and not var_data.get('target_hpa_metrics'):
            raise ValueError("HPA has no metric: set target_hpa_cpu_utilization, target_hpa_memory_utilization or target_hpa_metrics")
        if utilization and not var_data.get('target_set_resources'):
            # Utilization is a percentage of the request; with none the HPA can't compute it
            raise ValueError(f"{', '.join(utilization)} needs container requests: set target_set_resources True")
        return var_data

    def parse_tags(self,tags_string,variable_name):
        """
            Parse "key=value,key=value" into a dict, falling back to ":" as the
            separator when "=" does not fit every tag.
        """
        tags=[tag.strip() for tag in tags_string.split(",")]
        for separator in ("=",":"):
            try:
                return dict(tag.split(separator) for tag in tags)
            except ValueError:
                continue
        raise ValueError(f"{variable_name} must be comma-separated key=value (or key:value) pairs, got: {tags_string!r}")

    def get_tag_data(self, var_data):
        lookup={"dev":"Development","prod":"Production","stage":"Stage","sand":"Development","test":"Test"}
        var_data['stack']=self.stack
        var_data['environment']=lookup[self.stack]
        return var_data

    def get_secret(self,secret_name,region_name="us-east-1"):
        session = boto3.session.Session()
        client = session.client(
            service_name='secretsmanager',
            region_name=region_name,
        )

        try:
            get_secret_value_response = client.get_secret_value(
                SecretId=secret_name
            )
        except ClientError as e:
            print(e.response['Error']['Code'])
            if e.response['Error']['Code'] == 'ResourceNotFoundException':
                print("The requested secret " + secret_name + " was not found")
            elif e.response['Error']['Code'] == 'InvalidRequestException':
                print("The request was invalid due to:", e)
            elif e.response['Error']['Code'] == 'InvalidParameterException':
                print("The request had invalid params:", e)
            elif e.response['Error']['Code'] == 'DecryptionFailure':
                print("The requested secret can't be decrypted using the provided KMS key:", e)
            elif e.response['Error']['Code'] == 'InternalServiceError':
                print("An error occurred on service side:", e)
            # Fail here with the AWS cause. Returning None used to surface later as
            # "'NoneType' object has no attribute 'split'", hiding AccessDenied,
            # Throttling and every other code not listed above.
            raise RuntimeError(
                f"Could not read secret {secret_name} from Secrets Manager: "
                f"{e.response['Error']['Code']}") from e
        else:
            # Secrets Manager decrypts the secret value using the associated KMS CMK
            # Depending on whether the secret was a string or binary, only one of these fields will be populated
            if 'SecretString' in get_secret_value_response:
                text_secret_data = get_secret_value_response['SecretString']
                # latin-1 is what six.b() did on Python 3, so every Kubernetes secret
                # value stays byte-for-byte what it was. six was never a declared
                # dependency: it came in through python-dateutil 2.x, and dateutil 4
                # dropped it, which broke every deploy with ModuleNotFoundError.
                return base64.b64encode(text_secret_data.encode('latin-1')).decode('utf-8')
            else:
                print("binary data", get_secret_value_response['SecretBinary'])
                binary_secret_data = get_secret_value_response['SecretBinary']
                return binary_secret_data

    @contextmanager
    def disable_exception_traceback(self):
        """
        All traceback information is suppressed and only the exception type and value are printed
        """
        default_value = getattr(sys, "tracebacklimit", 1000)  # `1000` is a Python's default value
        sys.tracebacklimit = 0
        yield
        sys.tracebacklimit = default_value  # revert changes

    def checkAWSToken(self,ecr_account):
        """
        Check if AWS Token has expired
        """
        try:
            sts = boto3.client('sts')
            account=sts.get_caller_identity()['Account']
            self.account=account
            if (self.stack in ['stage','prod'] and account == ecr_account ) or (self.stack in ['dev','sand','test'] and account != ecr_account ):
                with self.disable_exception_traceback():
                    raise Exception(f"Stack '{self.stack}' is not consistent with AWS Account. Please login to the correct AWS Account. ")
        except ClientError as e:
            with self.disable_exception_traceback():
                if e.response['Error']['Code'] == 'ExpiredToken':
                    raise Exception("ExpiredToken: AWS Token has expired") from None
                else:
                    raise Exception(f"{repr(e)}. k8sdeploy requires valid AWS Token") from None
        except NoCredentialsError as e1:
            with self.disable_exception_traceback():
                raise Exception(f"{repr(e1)}. k8sdeploy requires valid AWS Token") from None

    def get_cert_arn(self,var_data):
        arn= None
        if 'aws_load_balancer_ssl_cert' in var_data:
            arn= var_data['aws_load_balancer_ssl_cert']
        else:
            acm=boto3.client('acm')
            all_certs=acm.list_certificates()
            for cert in all_certs['CertificateSummaryList']:
                if cert['DomainName'].endswith(f"{self.stack}.apis.huit.harvard.edu"):
                    arn= cert['CertificateArn']
        if not arn:
            raise Exception("Unable to find ARN for ALB Certificate")

        var_data['aws_load_balancer_ssl_cert']=arn
        return var_data

    def read_variable_file(self,filename):
        with open(filename, 'r') as f1:
            return yaml.safe_load(f1.read())

    def generate_secret_configmap_data(self,var_data):
        data={"secret":{},"configmap":{}} 
        if 'target_app_secrets_ref' in var_data:
            for itm in var_data['target_app_secrets_ref']:
                for i in itm:
                    secret_name="{0}/{1}".format(self.stack,itm[i])
                    value=self.get_secret(secret_name)
                    data["secret"][i]="".join(value.split())
        if 'target_app_env' in var_data:
            for itm in var_data['target_app_env']:
                data["configmap"][itm['name']]="".join(itm['value'].split())
        return data

    def load_template(self,template_name,data):
        path=f"{self.default_path}/templates"
        templateLoader = jinja2.FileSystemLoader(searchpath=path)
        template_env=jinja2.Environment(loader=templateLoader, autoescape=True)
        template=template_env.get_template(f"{template_name}.j2")
        return template.render(**data)
    
    def check_kubeconfig_cluster(self):
        """
            kubectl deploys to whatever the current context points at. Fail
            when that is not the cluster these k8s vars resolve to, e.g. a
            kubeconfig written for the gen1 cluster while the app targets gen2.
        """
        result=run(['kubectl','config','view','--minify','-o','jsonpath={.contexts[0].context.cluster}'],
                   capture_output=True, encoding='UTF-8')
        context_cluster=result.stdout.strip()
        # aws eks update-kubeconfig names the cluster entry by its ARN
        if result.returncode != 0 or ':cluster/' not in context_cluster:
            print(f"WARNING: could not confirm the current kubectl context targets {self.cluster_name}", file=sys.stderr)
            return
        if context_cluster.rsplit('/',1)[-1] != self.cluster_name:
            with self.disable_exception_traceback():
                raise Exception(f"The current kubectl context targets {context_cluster}, but these k8s vars deploy to "
                                f"{self.cluster_name}. Run: aws eks update-kubeconfig --name {self.cluster_name}")

    def wait_api_availability(self):
        attempts=0
        wait=True
        while wait: 
            cluster=self.eks.describe_cluster(name=self.cluster_name)
            if cluster['cluster']['status'] !='ACTIVE':
                sleep(10)
                if attempts >30:
                    with self.disable_exception_traceback():
                        raise Exception("EKS Cluster is not ready! Waited for 5 minutes and still unavailable. Please retry later.")
            else:
                wait=False
            attempts += 1
        return  cluster['cluster']['resourcesVpcConfig']
    
    def wait_api_reachable(self,attempts=18,delay_seconds=10):
        """
            An ACTIVE cluster is not necessarily reachable from this runner: a
            just-added publicAccessCidrs entry can lag. Retry before the first
            apply so that lag fails here, clearly, rather than as a confusing
            openapi download timeout on the namespace manifest.
        """
        command=['kubectl','get','--raw=/readyz','--request-timeout=10s']
        for attempt in range(1,attempts+1):
            result=run(command, capture_output=True, encoding='UTF-8')
            if result.returncode == 0:
                return
            print(f"Kubernetes API not reachable yet (attempt {attempt}/{attempts}): {result.stderr.strip()}")
            if attempt < attempts:
                sleep(delay_seconds)
        print(f"ERROR: Kubernetes API for {self.cluster_name} unreachable; check this runner's IP is in the cluster's publicAccessCidrs", file=sys.stderr)
        raise CalledProcessError(result.returncode, command, output=result.stdout, stderr=result.stderr)

    def load_deploy(self,template,action):
        """
            Render a template and hand it to kubectl. A non-zero kubectl exit
            raises CalledProcessError so the deploy fails instead of going green.
        """
        rendered=self.load_template(template,self.vars)
        with tempfile.NamedTemporaryFile(mode='w+', suffix='.yaml', delete=False) as temp_file:
            temp_file.write(rendered)
        command=['kubectl', action ,'-f',temp_file.name ]
        if action == "delete":
            # Already gone is the goal of a delete, not a failure
            command.append('--ignore-not-found')
        try:
            if template == "deployment":
                result=check_output(command, encoding='UTF-8')
                if "unchanged" in result:
                    self.rollout_restart=True
                else:
                    print(result)
            else:
                run(command, check=True)
        except CalledProcessError as error:
            if error.output:
                print(error.output)
            print(f"ERROR: kubectl {action} of the {template} manifest failed (exit {error.returncode})", file=sys.stderr)
            raise
        finally:
            # Rendered secrets must not outlive the run
            os.unlink(temp_file.name)

    def current_replica_count(self):
        """
            The Deployment's live replica count, or None when it doesn't exist
            yet. With an HPA this is rendered back unchanged, so a deploy never
            undoes a scale-up.
        """
        output=check_output(['kubectl', "get", "deployment", self.vars['target_app_name'],
                             "-n", f"{self.vars['target_namespace']}",
                             "-o", "jsonpath={.spec.replicas}", "--ignore-not-found"], encoding='UTF-8').strip()
        return int(output) if output.isdigit() else None

    def remove_hpa(self):
        """
            Delete the HPA k8sdeploy created for this app, found by label, so an
            app that turns autoscaling off stops being scaled. A hand-applied
            HPA lacks the label and is left alone.
        """
        run(['kubectl', "delete", "hpa",
             "-n", f"{self.vars['target_namespace']}",
             "-l", f"app={self.vars['target_app_name']},app.kubernetes.io/managed-by=k8sdeploy",
             "--ignore-not-found"], check=True)

    def deployment_rollout_restart(self):
        run(['kubectl', "rollout", "restart" ,
             f"deployment.apps/{self.vars['target_app_name']}",
             "-n", f"{self.vars['target_namespace']}"], check=True)

    def wait_for_rollout(self):
        """
            Block until the Deployment's new pods are ready. kubectl apply only
            proves the API server accepted the manifest; an image that cannot be
            pulled, or a pod that never passes readiness, only shows up here.
            A stuck rollout fails on the Deployment's progressDeadlineSeconds;
            the timeout is only a backstop against waiting forever.
        """
        timeout=self.vars.get('target_rollout_timeout_seconds')
        if timeout is None or timeout == '' or int(timeout) == 0:
            return
        run(['kubectl', "rollout", "status",
             f"deployment.apps/{self.vars['target_app_name']}",
             "-n", f"{self.vars['target_namespace']}",
             f"--timeout={int(timeout)}s"], check=True)

    def deploy_objects(self,action="apply",delete_namespace=False):
        self.check_kubeconfig_cluster()
        # First double check API is Ready after adding 
        # GH Runner Ip4 to cluster config 
        self.wait_api_availability()
        self.wait_api_reachable()
        # Check AWS Token
        self.checkAWSToken(self.vars['ecr_account_id'])
        # Namespace
        if action != "delete":
            self.load_deploy("namespace",action)
        # secrets and configmaps
        if self.vars['secret']:
            self.load_deploy("secret",action)
        if self.vars['configmap']:
            self.load_deploy("configmap",action)
        # Deploy k8s objects
        if self.vars['deploy_type'].lower() == 'api':
            hpa_enabled=self.vars.get('target_hpa_enabled') and action != "delete"
            if hpa_enabled:
                self.vars['target_live_replica_count']=self.current_replica_count()
            self.load_deploy("deployment",action)
            if hpa_enabled:
                self.load_deploy("hpa",action)
            else:
                self.remove_hpa()
            if self.vars['create_service']:
                self.load_deploy("service",action)
            if self.vars['create_ingress']:
                self.load_deploy("ingress",action)
            if self.rollout_restart:
                self.deployment_rollout_restart()
            if action != "delete":
                self.wait_for_rollout()
        elif self.vars['deploy_type'].lower() in ['job','cronjob']:
            self.load_deploy("job",action)
        # namespace delete
        if action=="delete" and delete_namespace:
            self.load_deploy("namespace",action)

class EksUpateConfig():
    def __init__(self,stack: str,github_runner_ip: str,var_filename: str=None):
        self.stack=stack
        self.cluster_name=resolve_cluster_name(self.stack,read_cluster_vars(var_filename))
        self.ip4 = github_runner_ip
        self.eks=boto3.client('eks')

    @contextmanager
    def disable_exception_traceback(self):
        """
        All traceback information is suppressed and only the exception type and value are printed
        """
        default_value = getattr(sys, "tracebacklimit", 1000)  # `1000` is a Python's default value
        sys.tracebacklimit = 0
        yield
        sys.tracebacklimit = default_value  # revert changes

    def get_cluster_config(self):
        attempts=0
        wait=True
        while wait: 
            cluster=self.eks.describe_cluster(name=self.cluster_name)
            if cluster['cluster']['status'] !='ACTIVE':
                sleep(10)
                if attempts >30:
                    with self.disable_exception_traceback():
                        raise Exception("EKS Cluster is not ready! Thirty tries and waited for 5 minutes. Please retry later.")
            else:
                wait=False
            attempts += 1
        return  cluster['cluster']['resourcesVpcConfig']
    
    def wait_for_cidr(self,cidr: str):
        """
            update_cluster_config returns as soon as EKS accepts the change, but
            describe_cluster keeps reporting the old publicAccessCidrs until it
            is applied, and only then can this runner reach the API. Polls
            describe_cluster rather than describe_update because the GitHub
            deploy roles are not granted eks:DescribeUpdate.
        """
        attempts=0
        while cidr not in self.eks.describe_cluster(name=self.cluster_name)['cluster']['resourcesVpcConfig']['publicAccessCidrs']:
            if attempts >60:
                with self.disable_exception_traceback():
                    raise Exception(f"{cidr} still not in {self.cluster_name} publicAccessCidrs after 10 minutes")
            sleep(10)
            attempts += 1
        print(f"{cidr} is now in {self.cluster_name} publicAccessCidrs")

    def update_config(self,action: str):
        wait=True
        attempts=0
        while wait:
            resources_vpc_config= self.get_cluster_config()
            if action.lower() != 'delete':
                resources_vpc_config['publicAccessCidrs'].append(f"{self.ip4}/32")
                resources_vpc_config['publicAccessCidrs']=list(set(resources_vpc_config['publicAccessCidrs']))
            else:
                if f"{self.ip4}/32" in resources_vpc_config['publicAccessCidrs']:
                    resources_vpc_config['publicAccessCidrs'].remove(f"{self.ip4}/32")
            try:
                self.eks.update_cluster_config(name=self.cluster_name,resourcesVpcConfig={"publicAccessCidrs":resources_vpc_config['publicAccessCidrs']})
                if action.lower() != 'delete':
                    # The runner cannot reach the API until the update lands, and a
                    # cleanup that runs before then finds no IP to remove and leaks it
                    self.wait_for_cidr(f"{self.ip4}/32")
                wait=False
            except self.eks.exceptions.InvalidParameterException as e:
                # parameters should be correct unless Cluster is already at the desired configuration
                if "Cluster is already at the desired configuration" in str(e):
                    print("Cluster is already at the desired configuration")
                    wait=False
            except self.eks.exceptions.ResourceInUseException as e:
                print("ResourceInUseException")
                sleep(30)
            if attempts >10:
                with self.disable_exception_traceback():
                    raise Exception(f"Attempting to {action} GH Runner IP. Please double check IP: {self.ip4} access on {self.cluster_name}")
            attempts += 1
        return resources_vpc_config