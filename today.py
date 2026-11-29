import re
import datetime
from dateutil import relativedelta
import requests
import os
import time
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# GitHub GraphQL can time out at its gateway on heavy commit history
# pages. These replies are transient, so retry them before failing.
TRANSIENT_STATUSES = frozenset({
    HTTPStatus.BAD_GATEWAY,
    HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
})
MAX_HISTORY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 5


class GitHubStatsGenerator:
    """
    A class to generate GitHub stats for a user, including repos, stars, commits, and LOC.
    """

    def __init__(self):
        self.access_token = os.environ.get('ACCESS_TOKEN')
        self.user_name = os.environ.get('USER_NAME', "ntananh")
        
        if not self.access_token:
            raise ValueError("ACCESS_TOKEN environment variable required")
        if not self.user_name:
            raise ValueError("USER_NAME environment variable required")
            
        self.headers = {'authorization': 'token ' + self.access_token}
        self.owner_id = None
        self.verified_emails = []
        self.query_count = {
            'user_getter': 0,
            'follower_getter': 0,
            'graph_repos_stars': 0,
            'recursive_loc': 0,
            'graph_commits': 0,
            'loc_query': 0,
            'email_query': 0
        }
        
        if not os.path.exists('cache'):
            os.makedirs('cache')

    def initialize(self):
        """Initialize by fetching user data and setting owner_id"""
        user_data, _ = self.perf_counter(self.user_getter, self.user_name)
        self.owner_id = user_data
        self.verified_emails = self.get_verified_emails()
        logger.info(f"Initialized for user {self.user_name} with {len(self.verified_emails)} verified emails")
        return user_data

    def get_verified_emails(self):
        """Get all verified emails for the authenticated user via REST API"""
        self.query_count_increment('email_query')
        try:
            r = requests.get(
                "https://api.github.com/user/emails",
                headers=self.headers,
                timeout=30
            )
            if r.status_code == 200:
                emails = [e['email'] for e in r.json() if e.get('verified')]
                logger.info(f"Found {len(emails)} verified emails")
                return emails
            else:
                logger.warning(f"Email query failed: {r.status_code}")
                return []
        except Exception as e:
            logger.warning(f"Could not fetch verified emails: {e}")
            return []

    def daily_readme(self, birthday):
        """Returns the length of time since given birthday"""
        diff = relativedelta.relativedelta(datetime.datetime.today(), birthday)
        return '{} {}, {} {}, {} {}{}'.format(
            diff.years, 'year' + self.format_plural(diff.years),
            diff.months, 'month' + self.format_plural(diff.months),
            diff.days, 'day' + self.format_plural(diff.days),
            ' 🎂' if (diff.months == 0 and diff.days == 0) else '')

    def format_plural(self, unit):
        """Returns 's' if unit is not 1, otherwise empty string"""
        return 's' if unit != 1 else ''

    def simple_request(self, func_name, query, variables, retry_count=0, max_retries=3):
        """Make a GraphQL request to GitHub API with retry logic"""
        try:
            request = requests.post(
                'https://api.github.com/graphql',
                json={'query': query, 'variables': variables},
                headers=self.headers,
                timeout=30
            )
            
            if request.status_code == 200:
                return request
            elif request.status_code == 403 and retry_count < max_retries:
                logger.warning(f"Rate limit hit, waiting 60s before retry {retry_count + 1}/{max_retries}")
                time.sleep(60)
                return self.simple_request(func_name, query, variables, retry_count + 1, max_retries)
            else:
                raise Exception(f'{func_name} failed with status {request.status_code}: {request.text}')
                
        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed for {func_name}: {e}")
            raise

    def query_count_increment(self, func_id):
        """Track number of API calls by function"""
        self.query_count[func_id] += 1

    def graph_commits(self, start_date, end_date):
        """Get total commit count for user within date range"""
        self.query_count_increment('graph_commits')
        query = '''
        query($start_date: DateTime!, $end_date: DateTime!, $login: String!) {
            user(login: $login) {
                contributionsCollection(from: $start_date, to: $end_date) {
                    contributionCalendar {
                        totalContributions
                    }
                }
            }
        }'''
        
        variables = {'start_date': start_date, 'end_date': end_date, 'login': self.user_name}
        request = self.simple_request('graph_commits', query, variables)
        return int(request.json()['data']['user']['contributionsCollection']['contributionCalendar']['totalContributions'])

    def graph_repos_stars(self, count_type, owner_affiliation, cursor=None):
        """Get repository or star count for user"""
        self.query_count_increment('graph_repos_stars')
        query = '''
        query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
            user(login: $login) {
                repositories(first: 100, after: $cursor, ownerAffiliations: $owner_affiliation, isFork: false) {
                    totalCount
                    edges {
                        node {
                            ... on Repository {
                                nameWithOwner
                                stargazers {
                                    totalCount
                                }
                            }
                        }
                    }
                    pageInfo {
                        endCursor
                        hasNextPage
                    }
                }
            }
        }'''
        
        variables = {'owner_affiliation': owner_affiliation, 'login': self.user_name, 'cursor': cursor}
        request = self.simple_request('graph_repos_stars', query, variables)
        
        if count_type == 'repos':
            return request.json()['data']['user']['repositories']['totalCount']
        elif count_type == 'stars':
            total_stars = 0
            while True:
                repositories = request.json()['data']['user']['repositories']
                total_stars += self.stars_counter(repositories['edges'])
                if not repositories['pageInfo']['hasNextPage']:
                    return total_stars
                variables['cursor'] = repositories['pageInfo']['endCursor']
                self.query_count_increment('graph_repos_stars')
                request = self.simple_request('graph_repos_stars', query, variables)

    def stars_counter(self, data):
        """Count total stars in repositories"""
        total_stars = 0
        for node in data:
            # GitHub's GraphQL API can return node: null for a repo edge that
            # became inaccessible (deleted, transferred, visibility revoked)
            # between when the connection was built and when it was read.
            if node['node'] is None:
                continue
            total_stars += node['node']['stargazers']['totalCount']
        return total_stars

    def recursive_loc(self, owner, repo_name, data, cache_comment, addition_total=0, deletion_total=0, my_commits=0, cursor=None):
        """Fetch commit history recursively, calculating lines of code"""
        self.query_count_increment('recursive_loc')
        query = '''
        query ($repo_name: String!, $owner: String!, $cursor: String) {
            repository(name: $repo_name, owner: $owner) {
                defaultBranchRef {
                    target {
                        ... on Commit {
                            history(first: 100, after: $cursor) {
                                totalCount
                                edges {
                                    node {
                                        ... on Commit {
                                            committedDate
                                            additions
                                            deletions
                                            author {
                                                email
                                                user {
                                                    id
                                                }
                                            }
                                        }
                                    }
                                }
                                pageInfo {
                                    endCursor
                                    hasNextPage
                                }
                            }
                        }
                    }
                }
            }
        }'''
        
        variables = {'repo_name': repo_name, 'owner': owner, 'cursor': cursor}
        
        try:
            request = self.post_history(query, variables)
            request.raise_for_status()
            if request.status_code == 200:
                if request.json().get('errors'):
                    raise RuntimeError(f"Incomplete commit history for {owner}/{repo_name}")
                repo_data = request.json()['data']['repository']
                
                if not repo_data:
                    raise RuntimeError(f"Repository unavailable: {owner}/{repo_name}")
                if not repo_data['defaultBranchRef']:
                    logger.debug(f"No default branch for {owner}/{repo_name}")
                    return 0, 0, 0
                    
                history = repo_data['defaultBranchRef']['target']['history']
                loc_result = self.loc_counter_one_repo(
                    owner, repo_name, data, cache_comment, history,
                    addition_total, deletion_total, my_commits
                )
                return loc_result
                
            else:
                raise RuntimeError(f"Unexpected commit history status: {request.status_code}")
                
        except requests.exceptions.RequestException as e:
            logger.error(f"Request error for {owner}/{repo_name}: {e}")
            raise

    def post_history(self, query: str, variables: dict) -> requests.Response:
        """Return the history reply. Transient gateway errors are retried, with
        MAX_HISTORY_ATTEMPTS requests in total; then the last reply is returned."""
        for attempt in range(1, MAX_HISTORY_ATTEMPTS + 1):
            response = requests.post(
                'https://api.github.com/graphql',
                json={'query': query, 'variables': variables},
                headers=self.headers,
                timeout=30
            )
            if response.status_code not in TRANSIENT_STATUSES:
                return response
            if attempt == MAX_HISTORY_ATTEMPTS:
                return response

            delay = RETRY_BACKOFF_SECONDS * attempt
            logger.warning(
                f"History query got {response.status_code}, retry "
                f"{attempt}/{MAX_HISTORY_ATTEMPTS - 1} in {delay}s")
            time.sleep(delay)

        return response

    def loc_counter_one_repo(self, owner, repo_name, data, cache_comment, history, addition_total, deletion_total, my_commits):
        """Calculate lines of code statistics for a single repository"""
        for node in history['edges']:
            author = node['node']['author']
            
            # Check both user ID and verified email
            is_mine = False
            if author['user'] and author['user']['id'] == self.owner_id['id']:
                is_mine = True
            elif author['email'] and author['email'] in self.verified_emails:
                is_mine = True
                
            if is_mine:
                my_commits += 1
                addition_total += node['node']['additions']
                deletion_total += node['node']['deletions']

        if not history['edges'] or not history['pageInfo']['hasNextPage']:
            return addition_total, deletion_total, my_commits
        else:
            return self.recursive_loc(
                owner, repo_name, data, cache_comment,
                addition_total, deletion_total, my_commits,
                history['pageInfo']['endCursor']
            )

    def loc_query(self, owner_affiliation, comment_size=0, force_cache=False, cursor=None, edges=None):
        """Query all repositories and calculate total lines of code"""
        if edges is None:
            edges = []
            
        self.query_count_increment('loc_query')
        query = '''
        query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
            user(login: $login) {
                repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation, isFork: false) {
                    edges {
                        node {
                            ... on Repository {
                                nameWithOwner
                                defaultBranchRef {
                                    target {
                                        ... on Commit {
                                            history {
                                                totalCount
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    pageInfo {
                        endCursor
                        hasNextPage
                    }
                }
            }
        }'''
        
        variables = {'owner_affiliation': owner_affiliation, 'login': self.user_name, 'cursor': cursor}
        request = self.simple_request('loc_query', query, variables)
        
        if request.json()['data']['user']['repositories']['pageInfo']['hasNextPage']:
            edges += request.json()['data']['user']['repositories']['edges']
            return self.loc_query(
                owner_affiliation, comment_size, force_cache,
                request.json()['data']['user']['repositories']['pageInfo']['endCursor'],
                edges
            )
        else:
            return self.cache_builder(
                edges + request.json()['data']['user']['repositories']['edges'],
                comment_size, force_cache
            )

    def process_repo_loc(self, edge, data, cache_comment):
        """Process a single repository's LOC (for parallel execution)"""
        owner, repo_name = edge['node']['nameWithOwner'].split('/')
        loc = self.recursive_loc(owner, repo_name, data, cache_comment)
        expected_commits = edge['node']['defaultBranchRef']['target']['history']['totalCount']
        repo_hash = hashlib.sha256(edge['node']['nameWithOwner'].encode('utf-8')).hexdigest()
        return (repo_hash, expected_commits, loc)

    def cache_builder(self, edges, comment_size, force_cache, loc_add=0, loc_del=0):
        """Build and manage cache of repository statistics with parallel processing"""
        edges = [edge for edge in edges if edge['node'] is not None]
        cached = True
        filename = f'cache/{hashlib.sha256(self.user_name.encode("utf-8")).hexdigest()}.txt'
        
        # Check cache age
        if os.path.exists(filename):
            cache_age = time.time() - os.path.getmtime(filename)
            if cache_age > 86400:  # 24 hours
                logger.info("Cache older than 24 hours, forcing refresh")
                force_cache = True
        
        try:
            with open(filename, 'r') as f:
                data = f.readlines()
        except FileNotFoundError:
            data = []
            if comment_size > 0:
                data = ['This line is a comment block. Write whatever you want here.\n'] * comment_size

        cache_comment = data[:comment_size]
        data = data[comment_size:]
        if len(data) != len(edges) or force_cache:
            cached = False
            data = [
                f"{hashlib.sha256(edge['node']['nameWithOwner'].encode('utf-8')).hexdigest()} 0 0 0 0\n"
                for edge in edges
            ]

        # Collect repos that need updating
        repos_to_update = []
        for index in range(len(edges)):
            repo_hash, commit_count, *__ = data[index].split()
            
            expected_hash = hashlib.sha256(edges[index]['node']['nameWithOwner'].encode('utf-8')).hexdigest()
            if repo_hash != expected_hash:
                cached = False
                data[index] = f"{expected_hash} 0 0 0 0\n"
                commit_count = '0'

            if edges[index]['node']['defaultBranchRef'] is None:
                cached = False
                data[index] = f"{expected_hash} 0 0 0 0\n"
            else:
                expected_commits = edges[index]['node']['defaultBranchRef']['target']['history']['totalCount']
                if int(commit_count) != expected_commits:
                    repos_to_update.append((index, edges[index]))

        # Process repos in parallel if there are any to update
        if repos_to_update:
            cached = False
            logger.info(f"Updating {len(repos_to_update)} repositories in parallel...")
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = {
                    executor.submit(self.process_repo_loc, edge, data, cache_comment): index
                    for index, edge in repos_to_update
                }
                
                for future in as_completed(futures):
                    index = futures[future]
                    repo_hash, expected_commits, loc = future.result()
                    data[index] = f"{repo_hash} {expected_commits} {loc[2]} {loc[0]} {loc[1]}\n"
                    logger.info(f"Updated repo at index {index}")

        with open(filename, 'w') as f:
            f.writelines(cache_comment)
            f.writelines(data)

        for line in data:
            loc = line.split()
            if len(loc) >= 5:
                loc_add += int(loc[3])
                loc_del += int(loc[4])

        return [loc_add, loc_del, loc_add - loc_del, cached]

    def flush_cache(self, edges, filename, comment_size):
        """Clear and initialize cache file"""
        try:
            with open(filename, 'r') as f:
                data = []
                if comment_size > 0:
                    data = f.readlines()[:comment_size]
        except FileNotFoundError:
            data = []
            if comment_size > 0:
                data = ['This line is a comment block. Write whatever you want here.\n'] * comment_size

        with open(filename, 'w') as f:
            f.writelines(data)
            for node in edges:
                f.write(f"{hashlib.sha256(node['node']['nameWithOwner'].encode('utf-8')).hexdigest()} 0 0 0 0\n")

    def force_close_file(self, data, cache_comment):
        """Ensure data is saved before potential crash"""
        filename = f'cache/{hashlib.sha256(self.user_name.encode("utf-8")).hexdigest()}.txt'
        with open(filename, 'w') as f:
            f.writelines(cache_comment)
            f.writelines(data)
        logger.error(f'Partial data saved to {filename}')

    def add_archive(self):
        """Add archived repository data"""
        try:
            with open('cache/repository_archive.txt', 'r') as f:
                data = f.readlines()
                
            old_data = data
            data = data[7:len(data) - 3]
            
            added_loc, deleted_loc, added_commits = 0, 0, 0
            contributed_repos = len(data)
            
            for line in data:
                _, _, my_commits, *loc = line.split()
                added_loc += int(loc[0])
                deleted_loc += int(loc[1])
                if my_commits.isdigit():
                    added_commits += int(my_commits)
                    
            added_commits += int(old_data[-1].split()[4][:-1])
            return [added_loc, deleted_loc, added_loc - deleted_loc, added_commits, contributed_repos]
            
        except FileNotFoundError:
            logger.info("Repository archive file not found")
            return [0, 0, 0, 0, 0]

    def commit_counter(self, comment_size):
        """Count total commits from cache file"""
        total_commits = 0
        filename = f'cache/{hashlib.sha256(self.user_name.encode("utf-8")).hexdigest()}.txt'
        
        try:
            with open(filename, 'r') as f:
                data = f.readlines()
                data = data[comment_size:]
                
            for line in data:
                parts = line.split()
                if len(parts) >= 3:
                    total_commits += int(parts[2])
                    
            return total_commits
        except FileNotFoundError:
            return 0

    def user_getter(self, username):
        """Get user ID and creation time"""
        self.query_count_increment('user_getter')
        query = '''
        query($login: String!){
            user(login: $login) {
                id
                createdAt
                avatarUrl
                name
                bio
            }
        }'''
        
        variables = {'login': username}
        request = self.simple_request('user_getter', query, variables)
        user_data = request.json()['data']['user']
        return {'id': user_data['id']}

    def follower_getter(self, username):
        """Get follower count for user"""
        self.query_count_increment('follower_getter')
        query = '''
        query($login: String!){
            user(login: $login) {
                followers {
                    totalCount
                }
                following {
                    totalCount
                }
            }
        }'''
        
        variables = {'login': username}
        request = self.simple_request('follower_getter', query, variables)
        user_data = request.json()['data']['user']
        return {
            'followers': int(user_data['followers']['totalCount']),
            'following': int(user_data['following']['totalCount'])
        }

    def perf_counter(self, func, *args):
        """Measure function execution time"""
        start = time.perf_counter()
        func_return = func(*args)
        return func_return, time.perf_counter() - start

    def formatter(self, query_type, difference, func_return=False, whitespace=0):
        """Format and print timing information"""
        print('{:<23}'.format(' ' + query_type + ':'), sep='', end='')
        if difference > 1:
            print('{:>12}'.format('%.4f' % difference + ' s '))
        else:
            print('{:>12}'.format('%.4f' % (difference * 1000) + ' ms'))
            
        if whitespace:
            return f"{'{:,}'.format(func_return): <{whitespace}}"
        return func_return

    def generate_readme(self, template_readme: str, stats: dict) -> int:
        """Generate README from template with stats"""
        try:
            with open(template_readme, 'r') as f:
                template = f.read()

            # Extract placeholder lengths
            repo_placeholder_len = len("{{repos}}")
            stars_placeholder_len = len("{{stars}}")
            commits_placeholder_len = len("{{commits}}")
            followers_placeholder_len = len("{{followers}}")
            loc_placeholder_len = len("{{loc}}")
            loc_added_placeholder_len = len("{{loc_added}}")
            loc_removed_placeholder_len = len("{{loc_removed}}")

            # Format numbers with commas
            repos_formatted = f"{int(stats['repos'].replace(',', '')):,}"
            stars_formatted = f"{int(stats['stars'].replace(',', '')):,}"
            commits_formatted = f"{int(stats['commits'].replace(',', '')):,}"
            followers_formatted = f"{int(stats['followers'].replace(',', '')):,}"
            loc_formatted = f"{int(stats['loc'].replace(',', '')):,}"
            loc_added_num = f"{int(stats['loc_added'].replace(',', '')):,}"
            loc_removed_num = f"{int(stats['loc_removed'].replace(',', '')):,}"

            loc_added_formatted = f"{loc_added_num}++"
            loc_removed_formatted = f"{loc_removed_num}--"

            formatted = {
                'uptime': stats.get('uptime', ''),
                'repos': repos_formatted.ljust(repo_placeholder_len),
                'stars': stars_formatted.ljust(stars_placeholder_len).strip(),
                'commits': commits_formatted.ljust(commits_placeholder_len),
                'followers': followers_formatted.ljust(followers_placeholder_len).strip(),
                'loc': loc_formatted.ljust(loc_placeholder_len),
                'loc_added': loc_added_formatted.ljust(loc_added_placeholder_len),
                'loc_removed': loc_removed_formatted.ljust(loc_removed_placeholder_len),
                'quote': stats.get('quote', 'No Pain No Gain')
            }

            for key, value in formatted.items():
                template = template.replace(f"{{{{{key}}}}}", value)

            template = re.sub(r'(\+\+)\s+(\|)', r'\1\2', template)
            template = re.sub(r'(--)\s+(\))', r'\1 \2', template)

            with open("README.md", 'w') as f:
                f.write(template)

            logger.info("README.md generated successfully")
            return 0
            
        except FileNotFoundError:
            logger.error(f"Template file {template_readme} not found")
            return -1

    def run(self):
        """Main method to run the stats generator"""
        print('Calculation times:')

        # Initialize
        user_data, user_time = self.perf_counter(self.initialize)
        OWNER_ID = user_data
        self.formatter('account data', user_time)

        age_data, age_time = self.perf_counter(self.daily_readme, datetime.datetime(2001, 9, 6))
        self.formatter('age calculation', age_time)

        # Get LOC stats
        total_loc, loc_time = self.perf_counter(
            self.loc_query, ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'], 7)
        
        if total_loc[-1]:
            self.formatter('LOC (cached)', loc_time)
        else:
            self.formatter('LOC (no cache)', loc_time)

        commit_data, commit_time = self.perf_counter(self.commit_counter, 7)
        star_data, star_time = self.perf_counter(
            self.graph_repos_stars, 'stars', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])
        repo_data, repo_time = self.perf_counter(
            self.graph_repos_stars, 'repos', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])
        contrib_data, contrib_time = self.perf_counter(
            self.graph_repos_stars, 'repos', ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER'])

        # Get follower stats
        follower_info, follower_time = self.perf_counter(self.follower_getter, self.user_name)

        # Add archived repository data - FIXED comparison
        if self.owner_id['id'] == OWNER_ID['id']:
            archived_data = self.add_archive()
            for index in range(len(total_loc) - 1):
                total_loc[index] += archived_data[index]
            contrib_data += archived_data[-1]
            commit_data += int(archived_data[-2])

        # Create stats dictionary
        stats = {
            'uptime': age_data,
            'commits': f"{'{:,}'.format(commit_data)}",
            'stars': f"{'{:,}'.format(star_data)}",
            'repos': f"{'{:,}'.format(repo_data)}",
            'contrib': f"{'{:,}'.format(contrib_data)}",
            'followers': f"{'{:,}'.format(follower_info['followers'])}",
            'following': f"{'{:,}'.format(follower_info['following'])}",
            'loc': f"{'{:,}'.format(total_loc[2])}",
            'loc_added': f"{'{:,}'.format(total_loc[0])}",
            'loc_removed': f"{'{:,}'.format(total_loc[1])}"
        }

        # Generate README
        self.perf_counter(self.generate_readme, "README.template.md", stats)

        # Format and print remaining stats
        self.formatter('commit counter', commit_time)
        self.formatter('stars counter', star_time)
        self.formatter('repo counter', repo_time)
        self.formatter('contrib counter', contrib_time)
        self.formatter('follower stats', follower_time)

        print(f"\nTotal API queries: {sum(self.query_count.values())}")
        for key, value in self.query_count.items():
            print(f"\t{key}: {value}")

        print('\nGitHub Stats Summary:')
        print(f"Username: {self.user_name}")
        print(f"Age: {stats['uptime']}")
        print(f"Repositories: {stats['repos']}")
        print(f"Stars: {stats['stars']}")
        print(f"Commits: {stats['commits']}")
        print(f"Followers: {stats['followers']}")
        print(f"Following: {stats['following']}")
        print(f"Lines of Code (net): {stats['loc']}")
        print(f"Lines Added: {stats['loc_added']}")
        print(f"Lines Deleted: {stats['loc_removed']}")

        return stats


if __name__ == "__main__":
    stats_generator = GitHubStatsGenerator()
    stats = stats_generator.run()
