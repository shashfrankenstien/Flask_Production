from collections import defaultdict
from datetime import datetime as dt

from .base import BaseStateHandler



class SQLAlchemyState(BaseStateHandler):

	def __init__(self, uri, hist_limit=10) -> None:
		super().__init__()
		self.uri = uri
		self._validate_uri()
		if isinstance(hist_limit, bool) or not isinstance(hist_limit, int) or hist_limit < 0:
			raise ValueError("hist_limit must be a non-negative integer")
		self._hist_limit = hist_limit
		self.__tables_created = False

		try: # make sure required packages are installed
			import sqlalchemy
			import sqlalchemy_utils
		except ImportError:
			msg = f"Please install sqlalchemy and sqlalchemy-utils to use '{self.__class__.__name__}' class"
			print("=="*25)
			print(msg)
			print("=="*25)
			raise ImportError(msg)


	def _validate_uri(self):
		from sqlalchemy.engine.url import make_url
		url_validation = make_url(self.uri)

		if url_validation.drivername is None:
			raise ValueError("Invalid sqlalchemy URL. driver name missing")

		if url_validation.drivername != 'sqlite': # sqlite does not have the below
			if url_validation.host is None:
				raise ValueError("Invalid sqlalchemy URL. host name missing")

			if url_validation.username is None or url_validation.password is None:
				raise ValueError("Invalid sqlalchemy URL. credentials missing")

		if url_validation.database is None:
			raise ValueError("Invalid sqlalchemy URL. database name missing")


	def _ensure_create_table(self):
		if self.__tables_created is True:
			return
		self.__tables_created = True

		from sqlalchemy import create_engine, MetaData
		from sqlalchemy import Table, Column, String, Text, DateTime, Boolean, Integer, Index
		from sqlalchemy import select, insert, update
		from sqlalchemy_utils import database_exists, create_database

		self._engine = create_engine(self.uri)
		if not database_exists(self._engine.url):
			create_database(self._engine.url)
		self._meta = MetaData()

		# sqlalchemy table definitions
		self.fp_apps = Table(
			'fp_apps', self._meta,
			Column('app_id', String(50), primary_key=True),
			Column('app_unique_info', String(255)),
			Column('restart_dt', DateTime)
		)

		self.fp_state = Table(
			'fp_state', self._meta,
			Column('app_id', String(50), primary_key=True),
			Column('signature', String(50), primary_key=True),
			Column('readable', String(200)),
			Column('log', Text),
			Column('err', Text),
			Column('start_dt', DateTime),
			Column('end_dt', DateTime),
			Column('disabled', Boolean),
		)
		self.fp_state_hist = Table(
			'fp_state_hist', self._meta,
			Column('id', Integer, primary_key=True, autoincrement=True),
			Column('app_id', String(50), nullable=False),
			Column('signature', String(50), nullable=False),
			Column('archived_at', DateTime, nullable=False),
			Column('readable', String(200)),
			Column('log', Text),
			Column('err', Text),
			Column('start_dt', DateTime),
			Column('end_dt', DateTime),
			Column('disabled', Boolean),
		)
		Index(
			'ix_fp_state_hist_app_signature_archived',
			self.fp_state_hist.c.app_id,
			self.fp_state_hist.c.signature,
			self.fp_state_hist.c.archived_at
		)
		self._meta.create_all(self._engine)

		# update info to fp_apps table
		info_str = '\n'.join(self._cur_app_unique_info)
		restart_dt = dt.now()
		with self._engine.connect() as conn:
			app_row = conn.execute(select(self.fp_apps).where(self.fp_apps.c.app_id == self._cur_app_unique_info_hash)).all()
			if len(app_row) > 0:
				update(self.fp_apps).where(self.fp_apps.c.app_id == self._cur_app_unique_info_hash).values(restart_dt=restart_dt)
				if info_str != app_row[0].app_unique_info:
					print("=="*25)
					print(f"{self.__class__.__name__}: HASH COLLISION")
					print("=="*25)
			else:
				conn.execute(insert(self.fp_apps).values(app_id=self._cur_app_unique_info_hash, app_unique_info=info_str, restart_dt=restart_dt))
				conn.commit()


	def save_job_logs(self, job_obj):
		self._ensure_create_table()
		from sqlalchemy import select, insert, update
		signature = job_obj.signature_hash()
		logs = job_obj._logs_to_dict()

		with self._engine.begin() as conn: # engine.begin() automatically commits when with block exits
			stmt = select(self.fp_state).where(
				self.fp_state.c.signature == signature,
				self.fp_state.c.app_id == self._cur_app_unique_info_hash
			)
			db_job = conn.execute(stmt).all()
			if len(db_job) == 1: # has to return only 1 element as we are querying on primary keys
				if self._hist_limit > 0:
					old_state = db_job[0]
					conn.execute(insert(self.fp_state_hist).values(
						app_id=self._cur_app_unique_info_hash,
						signature=signature,
						archived_at=dt.now(),
						readable=old_state.readable,
						log=old_state.log,
						err=old_state.err,
						start_dt=old_state.start_dt,
						end_dt=old_state.end_dt,
						disabled=old_state.disabled
					))
				update_stmt = update(self.fp_state).where(
					self.fp_state.c.signature == signature,
					self.fp_state.c.app_id == self._cur_app_unique_info_hash
				)

			else: # no state exists. insert!
				update_stmt = insert(self.fp_state)

			conn.execute(update_stmt.values(
				app_id=self._cur_app_unique_info_hash,
				signature=signature,
				readable=job_obj.func_signature(),
				log=logs.get('log'),
				err=logs.get('err'),
				start_dt=logs.get('start'),
				end_dt=logs.get('end'),
				disabled=job_obj.is_disabled
			))
			if self._hist_limit == 0:
				conn.execute(
					self.fp_state_hist.delete().where(
						self.fp_state_hist.c.app_id == self._cur_app_unique_info_hash,
						self.fp_state_hist.c.signature == signature
					)
				)
			else:
				expired_ids = conn.execute(select(self.fp_state_hist.c.id).where(
					self.fp_state_hist.c.app_id == self._cur_app_unique_info_hash,
					self.fp_state_hist.c.signature == signature
				).order_by(
					self.fp_state_hist.c.archived_at.desc(),
					self.fp_state_hist.c.id.desc()
				).offset(self._hist_limit)) # offset here exclues self._hist_limit number of rows and takes everything older
				expired_ids = [i[0] for i in expired_ids.fetchall()]
				if expired_ids:
					conn.execute(
						self.fp_state_hist.delete().where(self.fp_state_hist.c.id.in_(expired_ids))
					)


	def __row_to_log_dict(self, row):
		return {
			'log': row.log,
			'err': row.err,
			'start': row.start_dt,
			'end': row.end_dt,
		}


	def restore_all_job_logs(self, jobs_list):
		self._ensure_create_table()
		from sqlalchemy import select, delete

		jobs = jobs_list.copy()
		with self._engine.connect() as conn:
			db_states = conn.execute(select(self.fp_state).where(self.fp_state.c.app_id == self._cur_app_unique_info_hash)).all()
			db_hist = conn.execute(select(self.fp_state_hist).where(self.fp_state_hist.c.app_id == self._cur_app_unique_info_hash)).all()

		states = {s.signature: s for s in db_states}
		hist_states = defaultdict(list)
		for h in db_hist:
			hist_states[h.signature].append(self.__row_to_log_dict(h))

		found_states = []
		job_signatures = set()
		for j in jobs:
			signature = j.signature_hash()
			job_signatures.add(signature)

			if signature in states:
				st = states[signature]
				j._logs_from_dict(self.__row_to_log_dict(st))
				if st.disabled:
					j.disable()
				found_states.append(signature)
				# print("restored", j)

			if signature in hist_states:
				j._logs_hist_from_list(hist_states[signature])

		# clean up other states that did not match current jobs list (possibly stale)
		with self._engine.begin() as conn:
			for sig, st in states.items():
				if sig not in found_states:
					conn.execute(delete(self.fp_state).where(
						self.fp_state.c.signature == sig,
						self.fp_state.c.app_id == self._cur_app_unique_info_hash
					))

			if job_signatures:
				conn.execute(delete(self.fp_state_hist).where(
					self.fp_state_hist.c.app_id == self._cur_app_unique_info_hash,
					self.fp_state_hist.c.signature.not_in(job_signatures)
				))
			else:
				conn.execute(delete(self.fp_state_hist).where(
					self.fp_state_hist.c.app_id == self._cur_app_unique_info_hash
				))

		print("* scheduler state restored from database *")
